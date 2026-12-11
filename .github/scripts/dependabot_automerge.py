"""SNS-only direct merge pilot; dry-run by default."""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SEMVER = re.compile(r'^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$')
REF = re.compile(r'^(?P<indent>\s*(?:-\s*)?uses:\s*)(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml)?|[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+)@(?P<version>v?\d+\.\d+\.\d+)(?P<tail>\s*(?:#.*)?)$')
# Only simple, explicit SemVer tags are auto-merged. SHA pins are deliberately excluded.
HUNK = re.compile(r'^@@ ', re.MULTILINE)


def patch_only(patch):
    """Only changed `uses:` references; no other lines or file changes."""
    if not patch or not HUNK.search(patch):
        return False
    old, new = [], []
    pairs = 0
    def check_pair():
        nonlocal pairs
        if not old and not new:
            return True
        if len(old) != 1 or len(new) != 1:
            return False
        a, b = REF.fullmatch(old[0]), REF.fullmatch(new[0])
        if not a or not b or a['indent'] != b['indent'] or a['repo'] != b['repo'] or a['tail'] != b['tail']:
            return False
        x, y = SEMVER.fullmatch(a['version']), SEMVER.fullmatch(b['version'])
        if not x or not y:
            return False
        av, bv = tuple(map(int, x.groups())), tuple(map(int, y.groups()))
        if av[:2] != bv[:2] or bv[2] <= av[2]:
            return False
        pairs += 1
        return True
    for line in patch.splitlines():
        if line.startswith('@@'):
            if not check_pair():
                return False
            old, new = [], []
        elif line.startswith(('--- ', '+++ ', '\\')):
            continue
        elif line.startswith('-'):
            old.append(line[1:])
        elif line.startswith('+'):
            new.append(line[1:])
        elif line.startswith(' '):
            if not check_pair():
                return False
            old, new = [], []
        else:
            return False
    return check_pair() and pairs > 0


def eligible_files(files):
    if not files:
        return False
    for f in files:
        path = f.get('filename', '')
        if not (path.startswith('.github/workflows/') and path.endswith(('.yml', '.yaml')) or
                path.startswith('.github/actions/') and path.endswith(('/action.yml', '/action.yaml'))):
            return False
        if f.get('status') != 'modified' or not patch_only(f.get('patch')):
            return False
    return True


class API:
    def __init__(self, token):
        self.token = token
    def request(self, path, method="GET", payload=None):
        url = 'https://api.github.com' + path
        req = urllib.request.Request(url, method=method, data=json.dumps(payload).encode() if payload is not None else None, headers={'Authorization': 'Bearer ' + self.token,
            'Content-Type': 'application/json', 'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28',
            'User-Agent': 'dependabot-patch-automerge'})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    def get(self, path):
        return self.request(path)
    def pages(self, path, collection=None):
        page = 1
        while True:
            join = '&' if '?' in path else '?'
            data = self.get(f'{path}{join}per_page=100&page={page}')
            if collection is not None:
                data = data.get(collection) if isinstance(data, dict) else None
            if not isinstance(data, list):
                raise RuntimeError('Unexpected pagination response')
            yield from data
            if len(data) < 100:
                break
            page += 1




TARGET = 'isceco/terraform-aws-sns-module'
REQUIRED = {'validate / workflow-summary', 'validate / terraform-security',
            'validate / terraform-test', 'validate / terraform-lint',
            'validate / terraform-fmt',
            'conventional_pull_request / Conventional Pull Request'}
PREVIEW = 'publish_pr_preview / Package and Publish'
SKIPPABLE = {'validate / terraform-execution', 'validate / terraform-docs',
             'terraform_module_release', 'backfill_oci_artifact', 'publish_oci_artifact'}

def check_results(checks, statuses):
    seen = {}
    for c in checks:
        name = c['name']
        if name in seen or c.get('status') != 'completed':
            return False
        seen[name] = c.get('conclusion')
    if not (REQUIRED | SKIPPABLE | {PREVIEW}) <= seen.keys():
        return False
    for name, result in seen.items():
        if result == 'success':
            continue
        if name == PREVIEW and result == 'failure':
            continue
        if name in SKIPPABLE and result == 'skipped':
            continue
        return False
    return all(s.get('state') == 'success' for s in statuses)

def view(api, number):
    query = """query($owner: String!, $repo: String!, $number: Int!) {
      repository(owner: $owner, name: $repo) {
        pullRequest(number: $number) {
          state isDraft mergeable mergeStateStatus reviewDecision headRefOid baseRefName
        }
      }
    }"""
    owner, repo = TARGET.split('/')
    for attempt in range(5):
        result = api.request('/graphql', 'POST', {
            'query': query, 'variables': {'owner': owner, 'repo': repo, 'number': number}})
        if result.get('errors'):
            raise RuntimeError('GraphQL review query failed')
        v = result['data']['repository']['pullRequest']
        if v['mergeable'] != 'UNKNOWN' and v['mergeStateStatus'] != 'UNKNOWN':
            return v
        if attempt < 4:
            time.sleep(3)
    return v

def evaluate(api, number):
    path = f'/repos/{TARGET}/pulls/{number}'
    pr = api.get(path)
    sha = pr['head']['sha']
    if (pr['state'] != 'open' or pr['draft'] or pr['user']['login'] != 'dependabot[bot]'
        or (pr['head'].get('repo') or {}).get('full_name') != TARGET or pr['base']['ref'] != 'main'
        or not pr['head']['ref'].startswith('dependabot/github_actions/')):
        return None, 'PR identity or target not eligible'
    files = list(api.pages(path + '/files'))
    if len(files) != pr['changed_files'] or not eligible_files(files):
        return None, 'not a complete patch-only workflow diff'
    for f in files:
        lines = f['patch'].splitlines()
        if sum(l.startswith('+') for l in lines) != f['additions'] or sum(l.startswith('-') for l in lines) != f['deletions']:
            return None, 'incomplete diff'
    checks = list(api.pages(f'/repos/{TARGET}/commits/{sha}/check-runs?filter=latest', 'check_runs'))
    statuses = list(api.pages(f'/repos/{TARGET}/commits/{sha}/statuses'))
    # REST statuses can include historical entries; keep newest per context.
    latest = {}
    for s in statuses:
        latest.setdefault(s['context'], s)
    if not check_results(checks, latest.values()):
        return None, 'missing, pending, duplicate or unacceptable checks'
    v = view(api, number)
    if (v['headRefOid'] != sha or v['state'] != 'OPEN' or v['isDraft'] or v['baseRefName'] != 'main'
        or v['mergeable'] != 'MERGEABLE' or v['mergeStateStatus'] not in {'CLEAN', 'UNSTABLE'}
        or v['reviewDecision'] not in {None, '', 'APPROVED'}):
        return None, 'mergeability, review or head changed'
    fresh = api.get(path)
    if (fresh['head']['sha'] != sha or fresh['base']['sha'] != pr['base']['sha']
            or fresh['state'] != 'open' or fresh['draft']):
        return None, 'PR or base changed during evaluation'
    return (sha, pr['base']['sha']), 'eligible under SNS pilot policy'

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--org', default='isceco', choices=['isceco'])
    parser.add_argument('--repo', default='terraform-aws-sns-module', choices=['terraform-aws-sns-module'])
    parser.add_argument('--pr', type=int, choices=[5, 7])
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if args.apply and args.pr is None:
        parser.error('--apply requires --pr 5 or --pr 7')
    token = os.environ.get('GH_TOKEN')
    if not token:
        parser.error('GH_TOKEN missing')
    api = API(token)
    repo = api.get('/repos/' + TARGET)
    if repo.get('archived') or repo.get('disabled') or repo.get('default_branch') != 'main' or not repo.get('allow_squash_merge'):
        raise RuntimeError('Squash merge unavailable')
    eligible = 0
    candidates = [p['number'] for p in api.pages(f'/repos/{TARGET}/pulls?state=open')
                  if p['user']['login'] == 'dependabot[bot]' and p['number'] in {5, 7}
                  and (args.pr is None or p['number'] == args.pr)]
    if args.apply and not candidates:
        raise RuntimeError('Selected PR is not an open pilot candidate')
    for number in candidates:
        sha, reason = evaluate(api, number)
        print(f'{TARGET}#{number}: {reason}', flush=True)
        if not sha:
            if args.apply:
                raise SystemExit(1)
            continue
        eligible += 1
        if args.apply:
            # Recheck immediately before the write; GitHub also verifies the head SHA.
            if evaluate(api, number)[0] != sha:
                raise RuntimeError('Eligibility changed')
            result = api.request(f'/repos/{TARGET}/pulls/{number}/merge', 'PUT', {'sha': sha[0], 'merge_method': 'squash'})
            if result.get('merged') is not True:
                raise RuntimeError('Merge not confirmed')
            print('MERGED', result.get('sha'))
        else:
            print('DRY-RUN: would merge', sha[0])
    print(f'SUMMARY candidates={len(candidates)} eligible={eligible} mode={"apply" if args.apply else "dry-run"}')

if __name__ == '__main__':
    main()
