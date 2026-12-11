"""Controlled multi-repository direct merge pilot."""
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

def check_results(checks, statuses, allow_preview_failure=False):
    problems = []
    seen = {}
    for c in checks:
        name = c['name']
        if name in seen:
            problems.append(f'duplicate check: {name}')
        seen[name] = c.get('conclusion')
        if c.get('status') != 'completed':
            problems.append(f'{name}: {c.get("status")}')
    for name in sorted((REQUIRED | SKIPPABLE | {PREVIEW}) - seen.keys()):
        problems.append(f'missing check: {name}')
    for name, result in seen.items():
        if result == 'success':
            continue
        if name == PREVIEW and result == 'failure' and allow_preview_failure:
            continue
        if name in SKIPPABLE and result == 'skipped':
            continue
        problems.append(f'{name}: {result}')
    for s in statuses:
        if s.get('state') != 'success':
            problems.append(f'commit status {s.get("context")}: {s.get("state")}')
    return problems

def view(api, target, number):
    query = """query($owner: String!, $repo: String!, $number: Int!) {
      repository(owner: $owner, name: $repo) {
        pullRequest(number: $number) {
          state isDraft mergeable mergeStateStatus reviewDecision headRefOid baseRefName
        }
      }
    }"""
    owner, repo = target.split('/')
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

def evaluate(api, target, branch, number, allow_preview_failure=False):
    path = f'/repos/{target}/pulls/{number}'
    pr = api.get(path)
    sha = pr['head']['sha']
    if (pr['state'] != 'open' or pr['draft'] or pr['user']['login'] != 'dependabot[bot]'
        or (pr['head'].get('repo') or {}).get('full_name') != target or pr['base']['ref'] != branch
        or not pr['head']['ref'].startswith('dependabot/github_actions/')):
        return None, 'PR identity or target not eligible'
    files = list(api.pages(path + '/files'))
    if len(files) != pr['changed_files'] or not eligible_files(files):
        return None, 'not a complete patch-only workflow diff'
    for f in files:
        lines = f['patch'].splitlines()
        if sum(l.startswith('+') for l in lines) != f['additions'] or sum(l.startswith('-') for l in lines) != f['deletions']:
            return None, 'incomplete diff'
    checks = list(api.pages(f'/repos/{target}/commits/{sha}/check-runs?filter=latest', 'check_runs'))
    statuses = list(api.pages(f'/repos/{target}/commits/{sha}/statuses'))
    # REST statuses can include historical entries; keep newest per context.
    latest = {}
    for s in statuses:
        latest.setdefault(s['context'], s)
    problems = check_results(checks, latest.values(), allow_preview_failure)
    if problems:
        return None, '; '.join(problems)
    v = view(api, target, number)
    if (v['headRefOid'] != sha or v['state'] != 'OPEN' or v['isDraft'] or v['baseRefName'] != branch
        or v['mergeable'] != 'MERGEABLE' or v['mergeStateStatus'] not in {'CLEAN', 'UNSTABLE'}
        or v['reviewDecision'] not in {None, '', 'APPROVED'}):
        return None, 'mergeability, review or head changed'
    fresh = api.get(path)
    if (fresh['head']['sha'] != sha or fresh['base']['sha'] != pr['base']['sha']
            or fresh['state'] != 'open' or fresh['draft']):
        return None, 'PR or base changed during evaluation'
    return (sha, pr['base']['sha']), 'eligible under provisional validation policy' + (' (preview failure exception)' if any(c['name'] == PREVIEW and c.get('conclusion') == 'failure' for c in checks) else '')

def main():
    parser = argparse.ArgumentParser(description='Controlled Dependabot direct merge pilot')
    parser.add_argument('--org', default='isceco', choices=['isceco'])
    parser.add_argument('--repo', help='Optional exact repository name')
    parser.add_argument('--simulate-preview-exception', action='store_true', help='Dry-run only: simulate accepting the exact preview failure across scoped repositories')
    parser.add_argument('--pr', type=int, help='Exact PR number; requires --repo')
    parser.add_argument('--apply', action='store_true', help='Merge one explicitly selected PR')
    parser.add_argument('--allow-preview-failure', action='store_true', help='Explicitly authorize the preview exception for the selected repository and PR')
    args = parser.parse_args()
    if args.pr is not None and (not args.repo or args.pr < 1):
        parser.error('--pr requires --repo and a positive number')
    if args.apply and (not args.repo or args.pr is None):
        parser.error('--apply requires --repo and --pr; batch merging disabled')
    if args.apply and args.simulate_preview_exception:
        parser.error('Simulation cannot be combined with apply')
    if args.allow_preview_failure and (not args.apply or not args.repo or args.pr is None):
        parser.error('--allow-preview-failure requires explicit single-PR apply')
    print(f'POLICY mode={"apply" if args.apply else "dry-run"} simulate_preview_exception={args.simulate_preview_exception} allow_preview_failure={args.allow_preview_failure}')
    token = os.environ.get('GH_TOKEN')
    if not token:
        parser.error('GH_TOKEN missing')
    api = API(token)
    repos = list(api.pages('/installation/repositories', 'repositories'))
    scanned = candidates = eligible = errors = merged = 0
    for item in repos:
        target = item['full_name']
        if (item['owner']['login'].lower() != args.org.lower()
                or not item['private'] or item.get('archived') or item.get('disabled')
                or not item['name'].startswith('terraform-aws-')
                or (args.repo and item['name'] != args.repo)):
            print(f'SKIP REPO {target}: outside scope')
            continue
        try:
            repo = api.get('/repos/' + target)
            if repo.get('archived') or repo.get('disabled') or not repo.get('allow_squash_merge'):
                print(f'SKIP REPO {target}: inactive or squash unavailable')
                continue
            repo_candidates = repo_eligible = repo_errors = 0
            scanned += 1
            print(f'SCAN {target}')
            for pr in api.pages(f'/repos/{target}/pulls?state=open'):
                if pr['user']['login'] != 'dependabot[bot]':
                    continue
                if args.pr is not None and pr['number'] != args.pr:
                    continue
                candidates += 1
                repo_candidates += 1
                number = pr['number']
                try:
                    sha, reason = evaluate(api, target, repo['default_branch'], number, args.simulate_preview_exception or args.allow_preview_failure or (not args.apply and target == TARGET))
                    print(f'{target}#{number}: {reason}', flush=True)
                    if sha:
                        eligible += 1
                        repo_eligible += 1
                        if not args.apply:
                            print('DRY-RUN: would merge', sha[0])
                        else:
                            # Repeat all checks immediately before the write.
                            verified, why = evaluate(api, target, repo['default_branch'], number, args.allow_preview_failure)
                            if verified != sha:
                                raise RuntimeError('Fresh validation changed: ' + why)
                            # GitHub enforces the head SHA, but has no atomic base SHA guard.
                            path = f'/repos/{target}/pulls/{number}'
                            fresh = api.get(path)
                            if (fresh['head']['sha'], fresh['base']['sha']) != verified:
                                raise RuntimeError('Head or base changed before merge')
                            result = api.request(path + '/merge', 'PUT', {'sha': verified[0], 'merge_method': 'squash'})
                            if result.get('merged') is not True or not result.get('sha'):
                                raise RuntimeError('Merge not confirmed by API')
                            merged += 1
                            confirmed = api.get(path)
                            if not confirmed.get('merged') or confirmed.get('merge_commit_sha') != result['sha']:
                                raise RuntimeError('Merge returned success but independent verification failed; inspect manually')
                            print('MERGED', result['sha'])
                except Exception as exc:
                    errors += 1
                    repo_errors += 1
                    print(f'ERROR {target}#{number}: {type(exc).__name__}: {exc}', file=sys.stderr)
            print(f'REPO SUMMARY {target}: candidates={repo_candidates} eligible={repo_eligible} rejected={repo_candidates-repo_eligible-repo_errors} errors={repo_errors}')
        except Exception as exc:
            errors += 1
            print(f'ERROR {target}: {type(exc).__name__}: {exc}', file=sys.stderr)
    print(f'SUMMARY accessible={len(repos)} scanned={scanned} candidates={candidates} eligible={eligible} errors={errors} merged={merged} mode={"apply" if args.apply else "dry-run"}')
    return 1 if errors or (args.apply and merged != 1) else 0

if __name__ == '__main__':
    sys.exit(main())
