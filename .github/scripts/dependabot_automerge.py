"""Centralized Dependabot patch merging; dry-run by default."""
import argparse
import base64
import subprocess
import tempfile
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
        elif line.startswith('\\'):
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


def repository_rejection(repo, apply=False):
    if not repo.get('private') or repo.get('archived') or repo.get('disabled'):
        return 'not private or inactive'
    squash = repo.get('allow_squash_merge')
    if squash is False:
        return 'squash explicitly disabled'
    if squash is not True and apply:
        return 'squash setting unavailable; refusing actual merge'
    return None


class API:
    def __init__(self, token):
        self.token = token
        self.refresh_at = 0
        self.apply = False
    def refresh(self):
        if not os.environ.get('APP_PRIVATE_KEY'):
            return
        if self.token and time.monotonic() < self.refresh_at:
            return
        def enc(data):
            return base64.urlsafe_b64encode(data).rstrip(b'=')
        now = int(time.time())
        msg = enc(b'{"alg":"RS256","typ":"JWT"}') + b'.' + enc(json.dumps({'iat':now-60,'exp':now+480,'iss':os.environ['APP_ID']}).encode())
        with tempfile.TemporaryDirectory() as d:
            key = os.path.join(d, 'key.pem')
            fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as f:
                f.write(os.environ['APP_PRIVATE_KEY'])
            sig = subprocess.run(['openssl','dgst','-sha256','-sign',key],input=msg,stdout=subprocess.PIPE,stderr=subprocess.PIPE,check=True).stdout
        jwt = (msg+b'.'+enc(sig)).decode()
        def app_request(path, payload=None):
            req = urllib.request.Request('https://api.github.com'+path, data=json.dumps(payload).encode() if payload is not None else None, headers={'Authorization':'Bearer '+jwt,'Accept':'application/vnd.github+json','Content-Type':'application/json','X-GitHub-Api-Version':'2022-11-28'})
            with urllib.request.urlopen(req,timeout=30) as r:
                return json.load(r)
        installation = app_request('/orgs/isceco/installation')
        permissions = {'contents':'write' if self.apply else 'read','pull_requests':'read','checks':'read','statuses':'read','actions':'read'}
        if self.apply: permissions['workflows']='write'
        info = app_request(f"/app/installations/{installation['id']}/access_tokens", {'permissions':permissions})
        self.token = info['token']
        self.refresh_at = time.monotonic()+2700
    def request(self, path, method="GET", payload=None):
        self.refresh()
        url = 'https://api.github.com' + path
        req = urllib.request.Request(url, method=method, data=json.dumps(payload).encode() if payload is not None else None, headers={'Authorization': 'Bearer ' + self.token,
            'Content-Type': 'application/json', 'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28',
            'User-Agent': 'dependabot-patch-automerge'})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as exc:
                # Never retry a merge write; its outcome may be ambiguous.
                if method != 'GET' or attempt == 3:
                    raise
                if exc.code in (429, 502, 503, 504) or (exc.code == 403 and (exc.headers.get('Retry-After') or exc.headers.get('X-RateLimit-Remaining') == '0')):
                    delay = int(exc.headers.get('Retry-After') or 2 ** (attempt+1))
                    if exc.headers.get('X-RateLimit-Remaining') == '0':
                        delay = max(delay, int(exc.headers.get('X-RateLimit-Reset', '0'))-int(time.time())+1)
                    if delay > 120: raise
                    time.sleep(max(1, delay))
                else: raise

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
          state isDraft mergeable mergeStateStatus reviewDecision headRefOid baseRefName baseRefOid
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
    if (v['baseRefOid'] != pr['base']['sha'] or v['headRefOid'] != sha or v['state'] != 'OPEN' or v['isDraft'] or v['baseRefName'] != branch
        or v['mergeable'] != 'MERGEABLE' or v['mergeStateStatus'] not in {'CLEAN', 'UNSTABLE'}
        or v['reviewDecision'] not in {None, '', 'APPROVED'}):
        return None, 'mergeability, review or head changed'
    fresh = api.get(path)
    if (fresh['head']['sha'] != sha or fresh['base']['sha'] != pr['base']['sha']
            or fresh['state'] != 'open' or fresh['draft']):
        return None, 'PR or base changed during evaluation'
    return (sha, pr['base']['sha']), 'eligible under configured validation policy' + (' (preview failure exception)' if any(c['name'] == PREVIEW and c.get('conclusion') == 'failure' for c in checks) else '')

def wait_for_main(api, target, branch, sha, deadline):
    """Require the expected release workflow on the exact merged commit."""
    path = f'/repos/{target}/actions/workflows/release.yml/runs?'+urllib.parse.urlencode({'head_sha':sha,'branch':branch,'event':'push'})
    while time.monotonic() < deadline:
        runs = list(api.pages(path, 'workflow_runs'))
        runs = [r for r in runs if r['head_sha']==sha and r['event']=='push' and r['head_branch']==branch]
        if runs:
            if len(runs)!=1:
                raise RuntimeError('Ambiguous post-merge workflow runs')
            run=runs[0]
            if run['status']=='completed':
                if run['conclusion']!='success':
                    raise RuntimeError('Post-merge release workflow: '+str(run['conclusion']))
                print('POST-MERGE SUCCESS', run['id'], flush=True)
                return
        time.sleep(15)
    raise RuntimeError('Post-merge workflow missing or timed out')


def main():
    parser=argparse.ArgumentParser(description='Central Dependabot patch automation')
    parser.add_argument('--repo')
    parser.add_argument('--pr',type=int)
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--strict-preview',action='store_true',help='Reject preview failures instead of accepting the configured exception')
    args=parser.parse_args()
    if args.pr is not None and (not args.repo or args.pr<1): parser.error('--pr requires --repo and positive number')
    if args.repo and not re.fullmatch(r'terraform-aws-[A-Za-z0-9_.-]+',args.repo): parser.error('Invalid repository')
    token=os.environ.get('GH_TOKEN')
    if not token and not (os.environ.get('APP_ID') and os.environ.get('APP_PRIVATE_KEY')): parser.error('Authentication missing')
    api=API(token); api.apply=args.apply
    allow=not args.strict_preview
    print(f'POLICY mode={"apply" if args.apply else "dry-run"} allow_preview_failure={allow}',flush=True)
    deadline=time.monotonic()+5*3600
    repos=list(api.pages('/installation/repositories','repositories'))
    work=[]; scanned=0
    for item in sorted(repos,key=lambda x:x['full_name']):
        target=item['full_name']
        if item['owner']['login'].lower()!='isceco' or not item['private'] or item.get('archived') or item.get('disabled') or not item['name'].startswith('terraform-aws-') or (args.repo and item['name']!=args.repo):
            print('SKIP REPO',target); continue
        repo=api.get('/repos/'+target)
        reason = repository_rejection(repo, args.apply)
        if reason:
            print(f'SKIP REPO {target}: {reason}', flush=True); continue
        if repo.get('allow_squash_merge') is not True:
            print(f'NOTE {target}: squash setting unavailable; dry-run eligibility is provisional', flush=True)
        scanned+=1
        print('SCAN',target,flush=True)
        for pr in sorted(list(api.pages(f'/repos/{target}/pulls?state=open')),key=lambda x:x['number']):
            if pr['user']['login']=='dependabot[bot]' and (args.pr is None or pr['number']==args.pr): work.append((target,pr['number']))
    if not scanned: raise RuntimeError('No repositories scanned; verify installation scope and repository settings')
    if args.pr and not work: raise RuntimeError('Selected open Dependabot PR not found')
    eligible=merged=skipped=errors=processed=0
    try:
        for target,number in work:
            if time.monotonic()>=deadline: raise RuntimeError('Execution deadline reached')
            path=f'/repos/{target}/pulls/{number}'
            repo=api.get('/repos/'+target)
            reason = repository_rejection(repo, args.apply)
            if reason:
                print(f'SKIP {target}#{number}: {reason}', flush=True)
                skipped+=1; processed+=1; continue
            branch=repo['default_branch']
            verified,reason=evaluate(api,target,branch,number,allow)
            print(f'{target}#{number}: {reason}',flush=True)
            if not verified:
                skipped+=1; processed+=1; continue
            eligible+=1
            if not args.apply:
                print('DRY-RUN: would merge',verified[0]); processed+=1; continue
            fresh,reason=evaluate(api,target,branch,number,allow)
            if fresh!=verified:
                print('SKIP: fresh validation changed',reason); skipped+=1; processed+=1; continue
            current=api.get(path)
            if (current['head']['sha'],current['base']['sha'])!=verified:
                print('SKIP: head or base changed'); skipped+=1; processed+=1; continue
            try:
                result=api.request(path+'/merge','PUT',{'sha':verified[0],'merge_method':'squash'})
            except urllib.error.HTTPError as exc:
                if exc.code in (405,409,422):
                    current=api.get(path)
                    if not current.get('merged'):
                        print('SKIP: GitHub refused merge',exc.code); skipped+=1; processed+=1; continue
                raise
            if result.get('merged') is not True or not result.get('sha'): raise RuntimeError('Merge not confirmed; inspect PR before retry')
            merged+=1; processed+=1
            confirmed=api.get(path)
            if not confirmed.get('merged') or confirmed.get('merge_commit_sha')!=result['sha']: raise RuntimeError('Merge verification failed')
            print('MERGED',target,number,result['sha'],flush=True)
            # Global stop on any downstream failure, as agreed. No automatic rollback.
            wait_for_main(api,target,branch,result['sha'],min(deadline,time.monotonic()+1200))
    except Exception as exc:
        errors+=1
        print(f'STOP: {type(exc).__name__}: {exc}',file=sys.stderr)
    finally:
        print(f'SUMMARY accessible={len(repos)} scanned={scanned} candidates={len(work)} eligible={eligible} skipped={skipped} merged={merged} errors={errors} unprocessed={len(work)-processed} mode={"apply" if args.apply else "dry-run"}',flush=True)
    return 1 if errors else 0

if __name__=='__main__':
    sys.exit(main())
