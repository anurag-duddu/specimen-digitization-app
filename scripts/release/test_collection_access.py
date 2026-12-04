"""Missing-only collection grants. Every private value in this suite is invented."""
import base64
from copy import deepcopy
from dataclasses import replace
import json
import re
import subprocess

import pytest

import collection_access as A
import data_release as D
from specimen_digitization.application.collection_profiles import (
    CollectionProfileRegistry, ProfileMapping, published_registry,
)
from test_owner_collection_access import ENCODED, INTAKE, OWNER
from test_simple_data_release import ADMIN, WORKER, artifact, encoded, private

PREPARED = D.reviewed.B._prepared


def registry(keys=A.ACCESS_KEYS, change=None):
    """Synthetic mappings over the real public tree, using no private bindings."""
    base = published_registry({}, environ={})
    profiles = []
    mappings = []
    for key in keys:
        profile = base.profiles[0].model_copy(update={'id': 'fixture-' + key, 'collection_id': key})
        if change:
            profile = change(profile)
        profiles.append(profile)
        mappings.append(ProfileMapping(collection_id=key, profile_id=profile.id, profile_version=profile.version))
    return CollectionProfileRegistry(version='synthetic-access', nodes=base.nodes,
                                     profiles=tuple(profiles), mappings=tuple(mappings))


def access(keys=A.ACCESS_KEYS[:2], second=True):
    return A.variables(OWNER, ENCODED if second else '', WORKER, PREPARED, keys)


def live(scope=None, complete=False):
    scope = scope or access()
    result = {}
    for who in scope.identities:
        result[f'{who}Organization'] = {'active': True}
        result[f'{who}Insects'] = deepcopy(A.wanted(who))
    for i, target in enumerate(scope.targets):
        result[f'c{i}'] = {'id': target.id.replace('-', ''), 'name': target.name,
                          'parentId': None if target.parent is None else target.parent.replace('-', ''),
                          'kind': None}
        for who in scope.identities:
            result[f'm{i}_{who}'] = deepcopy(A.wanted(who)) if complete else None
    return result


@pytest.fixture(autouse=True)
def private_logs(capsys, monkeypatch):
    outputs = []
    original = capsys.readouterr
    def capture():
        captured = original()
        outputs.append(captured.out + captured.err)
        return captured
    monkeypatch.setattr(capsys, 'readouterr', capture)
    yield
    capture()
    output = ''.join(outputs)
    assert not any(value in output for value in private(OWNER) | {INTAKE['tester_uid'], INTAKE['collection_id'], ENCODED})


def test_allowlist_names_existing_non_insects_nodes_and_only_the_geology_department():
    tree = json.loads((D.ROOT / PREPARED.TREE_PATH).read_text())
    nodes = {row['key']: row for row in tree['collections']}
    assert A.ACCESS_KEYS == ('fossil-invertebrates', 'paleobotany', 'fossil-vertebrates', 'birds', 'fishes',
                             'amphibians-and-reptiles', 'invertebrate-zoology', 'mammals', 'geology')
    assert len(set(A.ACCESS_KEYS)) == 9 and 'insects' not in A.ACCESS_KEYS
    # Economic Geology and Meteorites has no node, so it sits on the Geology department itself; every other key is
    # a collection under a department.
    assert [key for key in A.ACCESS_KEYS if nodes[key]['parent'] is None] == ['geology']


def test_real_published_registry_is_ready_and_release_waits_for_the_api_without_private_io(monkeypatch, capsys):
    """The nine profiles are published active and mapped; until the API serves them the step reads and writes
    nothing private."""
    real = published_registry({}, environ={})
    assert A.ready_keys(real) == A.ACCESS_KEYS
    # The API still serves the registry of the commit before the profiles were mapped: Insects only.
    before = real.model_dump(mode='json')
    before['mappings'] = [m for m in before['mappings'] if m['collection_id'] == 'insects']
    assert A.served_keys(A.ACCESS_KEYS, real, before) == ()
    monkeypatch.setattr(D, 'deployed_profiles', lambda: before)
    class NoIO:
        def call(self, *_args, **_kwargs):
            pytest.fail('No private reads or writes before the API serves the profiles')
    D.grant_collection_access(NoIO(), OWNER, ENCODED)
    output = capsys.readouterr().out
    assert output.count('\n') == 1 and 'waits until the API serves' in output
    assert all(key in output for key in A.ACCESS_KEYS)
    # Served by the API as published here: every key is granted.
    assert A.served_keys(A.ACCESS_KEYS, real, real.model_dump(mode='json')) == A.ACCESS_KEYS


def test_synthetic_registry_ready_subset_and_institutional_policy_alternative():
    collections = A.ACCESS_KEYS[:-1]
    assert A.ready_keys(registry(collections[::2])) == collections[::2]
    # A Geology collection without a mapping of its own resolves to the Geology department's profile, as the API
    # does, so mapping `geology` alone makes its three collections ready too; no Zoology collection is affected.
    assert A.ready_keys(registry(('geology',))) == (
        'fossil-invertebrates', 'paleobotany', 'fossil-vertebrates', 'geology')
    assert A.ready_keys(registry(change=lambda p: p.model_copy(update={
        'harness_route': None, 'institutional_policy_approved': True}))) == A.ACCESS_KEYS


@pytest.mark.parametrize('reason', ['mapping', 'processing', 'harness', 'allowance', 'ledger', 'draft'])
def test_each_readiness_disqualifier(reason):
    def change(p):
        if reason == 'processing':
            return p.model_copy(update={'processing': None})
        if reason == 'harness':
            return p.model_copy(update={'harness_route': None, 'institutional_policy_approved': False})
        if reason == 'draft':
            return p.model_copy(update={'state': 'draft'})
        allowance = p.processing.program_allowance
        if reason == 'ledger':
            allowance = allowance.model_copy(update={'ledger_collection': 'botany'})
        elif reason == 'allowance':
            allowance = None
        return p.model_copy(update={'processing': p.processing.model_copy(update={'program_allowance': allowance})})
    candidate = registry(A.ACCESS_KEYS[:1], change)
    if reason == 'mapping':
        candidate = candidate.model_copy(update={'mappings': ()})
    assert A.ready_keys(candidate) == ()


def test_registry_refuses_a_second_cap_beside_the_insects_ledger():
    """Readiness relies on this: every ready profile shares the one Insects ledger and its cap."""
    base = published_registry({}, environ={})
    def other_cap(p):
        allowance = p.processing.program_allowance
        return p.model_copy(update={'processing': p.processing.model_copy(update={'program_allowance':
            allowance.model_copy(update={'allowance_micros': allowance.allowance_micros + 1})})})
    extra = registry(A.ACCESS_KEYS[:1], other_cap)
    with pytest.raises(ValueError, match='same program allowance'):
        CollectionProfileRegistry(version='synthetic-access', nodes=base.nodes,
                                  profiles=base.profiles + extra.profiles,
                                  mappings=base.mappings + extra.mappings)


def test_identity_and_collection_provenance_and_unhyphenated_uuids():
    scope = access()
    nodes = {node['key']: node for node in OWNER['hierarchy']['collections']}
    assert scope.owner == ADMIN['uid'] and scope.second == INTAKE['tester_uid'] and scope.worker == WORKER
    assert scope.org == INTAKE['organization_id'] and scope.insects == INTAKE['parent_collection_id']
    assert [(t.id, t.name, t.parent) for t in scope.targets] == [
        (nodes[k]['id'], nodes[k]['name'], nodes[nodes[k]['parent']]['id']) for k in scope.keys]
    assert all(t.parent is not None for t in scope.targets)
    assert A.missing_request(scope, live(scope, True)) is None


@pytest.mark.parametrize('change', ['org', 'parent', 'invalid', 'absent'])
def test_unrelated_or_invalid_optional_intake_input_is_left_out(change):
    payload = deepcopy(INTAKE)
    if change == 'org':
        payload['organization_id'] = payload['collection_id']
    if change == 'parent':
        payload['parent_collection_id'] = 'c0ffee00-0000-4000-8000-000000000098'
    value = 'invalid' if change == 'invalid' else '' if change == 'absent' else encoded(payload)
    assert A.variables(OWNER, value, WORKER, PREPARED, A.ACCESS_KEYS[:1]).second is None


@pytest.mark.parametrize('field,value', [('secondOrganization', None), ('secondOrganization', {'active': False}),
                                        ('secondInsects', None), ('secondInsects', A.OPERATOR),
                                        ('secondInsects', {**A.ADMIN, 'active': False}),
                                        ('secondInsects', {**A.ADMIN, 'canViewSensitive': False})])
def test_second_owner_requires_active_org_and_exact_insects_admin(field, value):
    scope = access()
    state = live(scope)
    state[field] = value
    assert A.eligible_second(scope, state).second is None


@pytest.mark.parametrize('worker,second', [(ADMIN['uid'], INTAKE['tester_uid']),
                                         (INTAKE['tester_uid'], INTAKE['tester_uid']),
                                         (WORKER, ADMIN['uid'])])
def test_identities_must_be_distinct(worker, second):
    with pytest.raises(A.Problem, match='identities are not distinct'):
        A.variables(OWNER, encoded({**INTAKE, 'tester_uid': second}), worker, PREPARED, A.ACCESS_KEYS[:1])


@pytest.mark.parametrize('keys', [(), ('insects',), ('zoology',), ('birds', 'birds'), ('unknown',)])
def test_builder_refuses_unbounded_keys(keys):
    with pytest.raises(ValueError):
        A.variables(OWNER, ENCODED, WORKER, PREPARED, keys)


@pytest.mark.parametrize('who', ['owner', 'second', 'worker'])
@pytest.mark.parametrize('field,value', [('active', False), ('role', 'reviewer'), ('canViewSensitive', 'opposite')])
def test_every_existing_membership_field_conflict_refuses_entire_plan(who, field, value):
    scope = access()
    state = live(scope)
    state[f'm1_{who}'] = deepcopy(A.wanted(who))
    state[f'm1_{who}'][field] = not A.wanted(who)[field] if value == 'opposite' else value
    with pytest.raises(A.Problem, match='existing memberships differ: paleobotany'):
        A.missing_request(scope, state)


@pytest.mark.parametrize('who', ['owner', 'second', 'worker'])
def test_equal_memberships_are_retained_and_absent_memberships_alone_inserted(who):
    scope = access()
    state = live(scope)
    state[f'm0_{who}'] = deepcopy(A.wanted(who))
    request = A.missing_request(scope, state)
    assert request['query'].count('collectionMember_insert') == 5
    assert f'insert0_{who}:' not in request['query']
    expected = A.wanted(who)
    # The equal row keeps an equality guard, so a revocation after planning aborts every insert.
    guard = (f'  m0_{who}: collectionMember(key: {{organizationId: $org, collectionId: $c0, uid: ${who}}})\n'
             f'      @check(expr: "this.active == true && this.role == \'{expected["role"]}\' '
             f'&& this.canViewSensitive == {str(expected["canViewSensitive"]).lower()}")')
    assert request['query'].count(guard) == 1
    assert request['query'].count('@check(expr: "this == null")') == 5
    assert A.missing_request(scope, live(scope, True)) is None


@pytest.mark.parametrize('field,value', [('name', 'Other'), ('parentId', INTAKE['collection_id']),
                                        ('id', INTAKE['collection_id']), ('kind', 'museum'), ('parentId', None)])
def test_live_target_collection_must_match_tree_and_artifact(field, value):
    state = live()
    state['c1'][field] = value
    with pytest.raises(A.Problem, match='collection prerequisites differ: paleobotany'):
        A.missing_request(access(), state)


@pytest.mark.parametrize('field,value', [('parentId', INTAKE['collection_id']), ('name', 'Other'), ('kind', 'museum')])
def test_live_geology_department_must_stay_a_root_without_kind(field, value):
    scope = access(('birds', 'geology'))
    assert A.missing_request(scope, live(scope)) is not None
    state = live(scope)
    state['c1'][field] = value
    with pytest.raises(A.Problem, match='collection prerequisites differ: geology'):
        A.missing_request(scope, state)


@pytest.mark.parametrize('who', ['owner', 'worker'])
@pytest.mark.parametrize('part', ['Organization', 'Insects'])
def test_required_live_preconditions_must_hold(who, part):
    state = live()
    state[who + part] = None
    with pytest.raises(A.Problem, match='membership differs'):
        A.missing_request(access(), state)


def expected_fields(scope, checked):
    """Literal document contract, independently enumerated for each bounded shape."""
    lines = []
    for who in scope.identities:
        rule = 'operator' if who == 'worker' else 'admin'
        sensitivity = 'false' if who == 'worker' else 'true'
        check = '\n      @check(expr: "this.active == true")' if checked else ''
        lines.append(f'  {who}Organization: organizationMember(key: {{organizationId: $org, uid: ${who}}}){check} {{ active }}')
        check = (f'\n      @check(expr: "this.active == true && this.role == \'{rule}\' && this.canViewSensitive == {sensitivity}")'
                 if checked else '')
        lines.append(f'  {who}Insects: collectionMember(key: {{organizationId: $org, collectionId: $insects, uid: ${who}}}){check} {{ active role canViewSensitive }}')
    for i, target in enumerate(scope.targets):
        parent = 'null' if target.key == 'geology' else f'vars.p{i}'
        check = ('\n      @check(expr: ' + json.dumps(f'this.name == {json.dumps(target.name)} && this.parentId == {parent} && this.kind == null') + ')' if checked else '')
        lines.append(f'  c{i}: collection(key: {{organizationId: $org, id: $c{i}}}){check} {{ id name parentId kind }}')
        for who in scope.identities:
            check = '\n      @check(expr: "this == null")' if checked else ''
            lines.append(f'  m{i}_{who}: collectionMember(key: {{organizationId: $org, collectionId: $c{i}, uid: ${who}}}){check} {{ active role canViewSensitive }}')
    return '\n'.join(lines)


@pytest.mark.parametrize('count', [1, 8, 9])
@pytest.mark.parametrize('second', [False, True])
def test_exact_rendered_read_and_transaction_for_each_bounded_shape(count, second):
    scope = access(A.ACCESS_KEYS[:count], second)
    declarations = ', '.join(['$org: UUID!', '$insects: UUID!']
                             + [f'${who}: String!' for who in scope.identities]
                             + [f'$c{i}: UUID!' for i in range(count)])
    read = A.read_request(scope)
    assert read == {'query': f'query ReadCollectionAccess({declarations}) {{\n{expected_fields(scope, False)}\n}}',
                    'variables': scope.values}
    inserts = []
    for i in range(count):
        for who in scope.identities:
            role, sensitive = ('operator', 'false') if who == 'worker' else ('admin', 'true')
            inserts.append(f'  insert{i}_{who}: collectionMember_insert(data: {{organizationId: $org, collectionId: $c{i}, uid: ${who}, active: true, role: "{role}", canViewSensitive: {sensitive}}})')
    # Geology, the ninth key, is a department node: no $p variable, and its check requires a null parentId.
    rooted = [i for i, t in enumerate(scope.targets) if t.key != 'geology']
    assert [t.key for t in scope.targets if t.parent is None] == (['geology'] if count == 9 else [])
    parents = ''.join(f', $p{i}: UUID!' for i in rooted)
    mutation = (f'mutation GrantCollectionAccess({declarations}{parents}) @transaction {{\n  query @redact {{\n'
                + expected_fields(scope, True) + '\n  }\n' + '\n'.join(inserts) + '\n}')
    request = A.missing_request(scope, live(scope))
    assert request == {'query': mutation, 'variables': {**scope.values, **{f'p{i}': scope.targets[i].parent for i in rooted}}}
    assert not any(word in mutation for word in ('_update', '_delete', 'upsert', '$role', '$sensitive'))
    assert set(re.findall(r'\$(\w+)', mutation)) == set(request['variables'])
    assert not any(value in mutation for value in private(OWNER) | {INTAKE['tester_uid']})


class Api:
    def __init__(self, scope=None, *, complete=False, lost=False, readback=True):
        self.scope = scope or access()
        self.state = live(self.scope, complete)
        self.writes, self.reads = [], []
        self.lost, self.readback = lost, readback

    def call(self, method, url, **kwargs):
        assert kwargs['private'] is True
        if method == 'GET':
            assert url == D.WORKER_UID_URL
            return {'payload': {'data': base64.b64encode(self.scope.worker.encode()).decode()}}
        if url.endswith(':executeGraphqlRead'):
            assert kwargs['idempotent'] is True
            self.reads.append(kwargs['body'])
            return {'data': deepcopy(self.state)}
        assert url.endswith(':executeGraphql') and kwargs['idempotent'] is False
        self.writes.append(kwargs['body'])
        if self.readback:
            for index, who in re.findall(r'insert(\d+)_(\w+):', kwargs['body']['query']):
                self.state[f'm{index}_{who}'] = deepcopy(A.wanted(who))
        if self.lost:
            raise D.Failure('lost ' + self.scope.owner)
        return {'data': {}}


def content(candidate):
    """A registry as its published.json would hold it."""
    return {'version': candidate.version, 'nodes': [n.model_dump(mode='json') for n in candidate.nodes],
            'profiles': [p.model_dump(mode='json') for p in candidate.profiles],
            'mappings': [m.model_dump(mode='json') for m in candidate.mappings]}


@pytest.fixture
def ready(monkeypatch):
    def published(bindings, *, environ):
        assert bindings == {} and environ == {}
        return registry(A.ACCESS_KEYS[:2])
    monkeypatch.setattr(D, 'published_registry', published)
    monkeypatch.setattr(D, 'deployed_profiles', lambda: content(registry(A.ACCESS_KEYS[:2])))


def test_served_keys_need_the_identical_mapping_and_profile_in_the_serving_commit():
    here = registry(A.ACCESS_KEYS[:3])
    assert A.served_keys(A.ACCESS_KEYS[:3], here, content(here)) == A.ACCESS_KEYS[:3]
    # The API still serves the previous commit, which lacks the third profile.
    assert A.served_keys(A.ACCESS_KEYS[:3], here, content(registry(A.ACCESS_KEYS[:2]))) == A.ACCESS_KEYS[:2]
    changed = content(here)
    changed['profiles'][1]['harness_route'] = None
    changed['profiles'][1]['institutional_policy_approved'] = False
    assert A.served_keys(A.ACCESS_KEYS[:3], here, changed) == (A.ACCESS_KEYS[0], A.ACCESS_KEYS[2])
    invalid = content(here)
    invalid['profiles'][2]['processing'] = 'not a policy'
    # One invalid entry makes the whole serving registry unreadable, so nothing counts as served.
    assert A.served_keys(A.ACCESS_KEYS[:3], here, invalid) == ()
    remapped = content(here)
    remapped['mappings'][1]['profile_version'] = '9.9.9'
    assert A.served_keys(A.ACCESS_KEYS[:3], here, remapped) == (A.ACCESS_KEYS[0], A.ACCESS_KEYS[2])
    for malformed in (None, [], {}, {'profiles': {}, 'mappings': []}, {'profiles': [], 'mappings': None}):
        assert A.served_keys(A.ACCESS_KEYS[:3], here, malformed) == ()


def test_an_ambiguous_mapping_in_the_serving_commit_is_not_served():
    """The API refuses a collection with two mappings, even when one of them names this exact profile."""
    here = registry(A.ACCESS_KEYS[:2])
    first = here.profiles[0]
    second = first.model_copy(update={'version': first.version + '-next'})
    serving = here.model_copy(update={
        'profiles': here.profiles + (second,),
        'mappings': here.mappings + (ProfileMapping(collection_id=first.collection_id, profile_id=second.id,
                                                    profile_version=second.version),)})
    assert serving.resolve(A.ACCESS_KEYS[0]).reason == 'ambiguous_mapping'
    assert A.served_keys(A.ACCESS_KEYS[:2], here, content(serving)) == A.ACCESS_KEYS[1:2]


def test_profiles_not_yet_served_wait_without_private_reads(ready, monkeypatch, capsys):
    monkeypatch.setattr(D, 'deployed_profiles', lambda: content(registry(A.ACCESS_KEYS[2:3])))
    class NoIO:
        def call(self, *_args, **_kwargs):
            pytest.fail('No private reads or writes before the API serves the profile')
    D.grant_collection_access(NoIO(), OWNER, ENCODED)
    output = capsys.readouterr().out
    assert 'waits until the API serves these profiles: ' + ', '.join(A.ACCESS_KEYS[:2]) in output
    assert '::warning::' not in output


def test_one_served_profile_is_granted_while_the_other_waits(ready, monkeypatch, capsys):
    monkeypatch.setattr(D, 'deployed_profiles', lambda: content(registry(A.ACCESS_KEYS[:1])))
    api = Api()
    D.grant_collection_access(api, OWNER, ENCODED)
    output = capsys.readouterr().out
    assert len(api.writes) == 1 and 'waits until the API serves these profiles: ' + A.ACCESS_KEYS[1] in output
    assert api.writes[0]['query'].count('collectionMember_insert') == 3
    assert api.writes[0]['variables']['c0'] and 'c1' not in api.writes[0]['variables']


@pytest.mark.parametrize('failure', [OSError('unreachable'), ValueError('unexpected API version'),
                                     subprocess.CalledProcessError(128, 'git'), subprocess.TimeoutExpired('curl', 45)])
def test_unconfirmed_serving_profiles_warn_and_write_nothing(ready, monkeypatch, capsys, failure):
    def deployed():
        raise failure
    monkeypatch.setattr(D, 'deployed_profiles', deployed)
    class NoIO:
        def call(self, *_args, **_kwargs):
            pytest.fail('No private reads or writes when the serving profiles are unconfirmed')
    D.grant_collection_access(NoIO(), OWNER, ENCODED)
    output = capsys.readouterr().out
    assert "::warning::bootstrap: the serving API's profiles are unconfirmed; collection access skipped: " \
        + ', '.join(A.ACCESS_KEYS[:2]) in output
    assert str(failure) not in output


SHA = 'a' * 40


def answers(version, published=b'{"mappings": [], "profiles": []}'):
    commands = []

    def run(command, **kwargs):
        commands.append((command, kwargs))
        assert kwargs['check'] and kwargs['capture_output'] and kwargs['timeout']
        out = json.dumps(version).encode() if command[0] == 'curl' else published
        return subprocess.CompletedProcess(command, 0, stdout=out)
    return run, commands


def test_deployed_profiles_reads_the_served_commit_from_the_public_repository():
    run, commands = answers({'source_sha': SHA, 'mode': 'production'})
    assert D.deployed_profiles(run) == {'mappings': [], 'profiles': []}
    (curl, curl_kwargs), (fetch, _), (show, _) = commands
    assert curl[0] == 'curl' and curl[-1] == 'https://specimen-api-716045864126.us-east4.run.app/version'
    # One bound for the whole exchange, no redirects, https only, a small body.
    for flag, value in (('--max-time', '30'), ('--max-redirs', '0'), ('--proto', '=https'), ('--max-filesize', '4096')):
        assert curl[curl.index(flag) + 1] == value
    assert '--location' not in curl and '-L' not in curl and '--fail' in curl
    assert curl_kwargs['timeout'] == D.VERSION_DEADLINE_SECONDS
    assert fetch[-6:] == ['fetch', '--quiet', '--no-tags', '--depth=1', 'origin', SHA]
    assert show[-2:] == ['show', f'{SHA}:{D.PUBLISHED_PATH}']
    assert (D.ROOT / D.PUBLISHED_PATH).is_file()


def test_a_trickled_version_answer_is_cut_off_by_the_overall_deadline(monkeypatch):
    """A real child that keeps sending a byte at a time is killed at the deadline."""
    import sys
    import time
    monkeypatch.setattr(D, 'VERSION_DEADLINE_SECONDS', 1)
    trickle = 'import sys, time\nwhile True:\n    sys.stdout.write("{"); sys.stdout.flush(); time.sleep(0.1)'

    def run(command, **kwargs):
        assert command[0] == 'curl'
        return subprocess.run([sys.executable, '-c', trickle], **kwargs)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        D.deployed_profiles(run)
    assert time.monotonic() - started < 10


def test_an_oversized_version_answer_is_refused():
    run, commands = answers({'source_sha': SHA, 'mode': 'production', 'padding': 'x' * 5000})
    with pytest.raises(ValueError):
        D.deployed_profiles(run)
    assert [command[0] for command, _ in commands] == ['curl']


@pytest.mark.parametrize('version', [{'source_sha': SHA, 'mode': 'development'}, {'source_sha': 'HEAD', 'mode': 'production'},
                                     {'source_sha': SHA.upper(), 'mode': 'production'}, {'mode': 'production'}])
def test_deployed_profiles_refuses_an_unexpected_version(version):
    run, commands = answers(version)
    with pytest.raises((ValueError, KeyError)):
        D.deployed_profiles(run)
    assert [command[0] for command, _ in commands] == ['curl']  # No git call for an unexpected version.


def test_rerun_writes_nothing_and_success_logs_only_counts_and_keys(ready, capsys):
    api = Api()
    D.grant_collection_access(api, OWNER, ENCODED)
    D.grant_collection_access(api, OWNER, ENCODED)
    assert len(api.writes) == 1 and len(api.reads) == 3
    output = capsys.readouterr().out
    assert 'inserted 6 rows across 2 collections: fossil-invertebrates, paleobotany' in output
    assert 'matches, skipped' in output


def test_lost_acknowledgement_is_reconciled_on_next_run_without_repeating_write(ready, capsys):
    api = Api(lost=True)
    D.grant_collection_access(api, OWNER, ENCODED)
    assert len(api.writes) == 1 and len(api.reads) == 1
    assert '::warning' in capsys.readouterr().out
    D.grant_collection_access(api, OWNER, ENCODED)
    assert len(api.writes) == 1 and len(api.reads) == 2


@pytest.mark.parametrize('mismatch', ['absent', 'inactive', 'role', 'sensitive', 'read_error'])
def test_readback_mismatch_is_the_fatal_case(ready, mismatch):
    api = Api(readback=False)
    if mismatch != 'absent':
        original = api.call
        def call(method, url, **kwargs):
            result = original(method, url, **kwargs)
            if url.endswith(':executeGraphql'):
                api.state = live(api.scope, True)
                if mismatch != 'read_error':
                    field, value = {'inactive': ('active', False), 'role': ('role', 'reviewer'),
                                    'sensitive': ('canViewSensitive', False)}[mismatch]
                    api.state['m1_owner'][field] = value
            if mismatch == 'read_error' and url.endswith(':executeGraphqlRead') and api.writes:
                raise D.Failure('private ' + ADMIN['email'])
            return result
        api.call = call
    with pytest.raises(D.Failure, match='readback differs or is incomplete') as caught:
        D.grant_collection_access(api, OWNER, ENCODED)
    assert not any(value in str(caught.value) for value in private(OWNER))
    assert len(api.writes) == 1


def test_changed_committed_tree_warns_and_writes_nothing(ready, monkeypatch, tmp_path, capsys):
    tree = tmp_path / PREPARED.TREE_PATH
    tree.parent.mkdir(parents=True)
    tree.write_bytes((PREPARED.ROOT / PREPARED.TREE_PATH).read_bytes() + b'\n')
    api = Api()
    monkeypatch.setattr(PREPARED, 'ROOT', tmp_path)
    D.grant_collection_access(api, OWNER, ENCODED)
    assert not api.writes and not api.reads
    output = capsys.readouterr().out
    assert output.count('::warning') == 1 and 'validation failed' in output


@pytest.mark.parametrize('problem', ['owner_worker', 'owner_org', 'worker_insects', 'target', 'collection', 'refused', 'private_error'])
def test_prewrite_failures_warn_once_and_continue_without_mutation(ready, problem, capsys):
    scope = replace(access(), worker=ADMIN['uid']) if problem == 'owner_worker' else access()
    api = Api(scope)
    if problem == 'owner_org':
        api.state['ownerOrganization'] = {'active': False}
    elif problem == 'worker_insects':
        api.state['workerInsects'] = {**A.OPERATOR, 'canViewSensitive': True}
    elif problem == 'target':
        api.state['m1_worker'] = {**A.OPERATOR, 'active': False}
    elif problem == 'collection':
        api.state['c1']['kind'] = 'museum'
    elif problem in ('refused', 'private_error'):
        original = api.call
        def call(method, url, **kwargs):
            if url.endswith(':executeGraphqlRead'):
                if problem == 'private_error':
                    raise ValueError(ADMIN['email'])
                return {'errors': [{'path': [ADMIN['uid']], 'message': ADMIN['email']}]}
            return original(method, url, **kwargs)
        api.call = call
    D.grant_collection_access(api, OWNER, ENCODED)
    assert not api.writes
    output = capsys.readouterr().out
    assert output.count('::warning') == 1


@pytest.mark.parametrize('reason', ['other_org', 'missing_admin', 'revoked_org', 'absent'])
def test_optional_second_omission_keeps_primary_and_worker_grants(ready, reason, capsys):
    api = Api()
    intake = ENCODED
    if reason == 'other_org':
        intake = encoded({**INTAKE, 'organization_id': INTAKE['collection_id']})
    elif reason == 'missing_admin':
        api.state['secondInsects'] = deepcopy(A.OPERATOR)
    elif reason == 'revoked_org':
        api.state['secondOrganization'] = None
    else:
        intake = ''
    D.grant_collection_access(api, OWNER, intake)
    assert len(api.writes) == 1
    assert '$second' not in api.writes[0]['query'] and 'second' not in api.writes[0]['variables']
    output = capsys.readouterr().out
    assert output.count(A.SECOND_OMITTED) == 1 and 'inserted 4 rows' in output


def test_transaction_precondition_refusal_warns_without_retry_or_readback(ready, capsys):
    api = Api()
    original = api.call
    def call(method, url, **kwargs):
        if url.endswith(':executeGraphql'):
            api.writes.append(kwargs['body'])
            return {'errors': [{'path': [ADMIN['uid']], 'message': ADMIN['email']}]}
        return original(method, url, **kwargs)
    api.call = call
    D.grant_collection_access(api, OWNER, ENCODED)
    assert len(api.writes) == 1 and len(api.reads) == 1
    assert all(api.state[f'm{i}_{who}'] is None for i in range(2) for who in api.scope.identities)
    assert capsys.readouterr().out.count('::warning') == 1


def test_lost_uncommitted_request_can_be_planned_again_on_later_run(ready):
    api = Api(lost=True, readback=False)
    D.grant_collection_access(api, OWNER, ENCODED)
    assert len(api.writes) == 1 and len(api.reads) == 1
    api.lost, api.readback = False, True
    D.grant_collection_access(api, OWNER, ENCODED)
    assert len(api.writes) == 2 and len(api.reads) == 3
    D.grant_collection_access(api, OWNER, ENCODED)
    assert len(api.writes) == 2


def test_all_conflicting_keys_are_named_and_no_part_of_ready_set_is_written(ready, capsys):
    api = Api()
    api.state['m0_owner'] = {**A.ADMIN, 'active': False}
    api.state['m1_worker'] = {**A.OPERATOR, 'role': 'reviewer'}
    D.grant_collection_access(api, OWNER, ENCODED)
    assert not api.writes
    output = capsys.readouterr().out
    assert 'existing memberships differ: fossil-invertebrates, paleobotany' in output
    assert output.count('::warning') == 1


@pytest.mark.parametrize('who', ['owner', 'worker'])
@pytest.mark.parametrize('field,value', [('active', False), ('role', 'reviewer'), ('canViewSensitive', None)])
def test_each_required_insects_field_is_checked(who, field, value):
    state = live()
    state[f'{who}Insects'][field] = value
    with pytest.raises(A.Problem, match='Insects membership differs'):
        A.missing_request(access(), state)


def test_bootstrap_wiring_runs_after_all_existing_steps(monkeypatch):
    calls = []
    payload = artifact()
    monkeypatch.setattr(D, '_bootstrap', lambda *_: calls.append('ordinary'))
    monkeypatch.setattr(D, 'bootstrap_intake_e2e', lambda *_: calls.append('intake'))
    monkeypatch.setattr(D, 'restore_owner_collection_access', lambda *_: calls.append('restore'))
    def grant(api, owner, intake):
        assert owner == payload and intake == ENCODED
        calls.append('grant')
    monkeypatch.setattr(D, 'grant_collection_access', grant)
    D.bootstrap(D.Release(object(), object(), artifact=encoded(payload), intake_artifact=ENCODED,
                          owner_access_artifact='synthetic-intent'))
    assert calls == ['ordinary', 'intake', 'restore', 'grant']


def test_bootstrap_without_owner_artifact_skips_new_step(monkeypatch, capsys):
    monkeypatch.setattr(D, '_bootstrap', lambda *_: None)
    monkeypatch.setattr(D, 'grant_collection_access', lambda *_: pytest.fail('Artifact required'))
    D.bootstrap(D.Release(object(), object()))
    assert capsys.readouterr().out == 'bootstrap: collection access artifact absent, skipped\n'
