"""Opt-in isolated SQL Connect transaction proof; every identifier is invented."""
from copy import deepcopy
import os
import re
from uuid import uuid4

import pytest
import requests

import collection_access as A
from specimen_digitization.application.production import sql_emulator_host
from test_collection_access import access

pytestmark = pytest.mark.skipif(os.getenv('SPECIMEN_TEST_SQL_EMULATOR') != 'true',
                               reason='Requires explicitly started isolated SQL Connect/PostgreSQL emulator')


@pytest.fixture
def lab(request):
    from dataclasses import replace
    host = sql_emulator_host()  # Rejects every cloud target and non-loopback host.
    session = requests.Session()
    session.trust_env = False
    session.headers['Authorization'] = 'Bearer owner'
    base = f'http://{host}/v1/projects/demo-specimen-data/locations/us-east4/services/specimen-digitization-service'
    scope = replace(access(getattr(request, 'param', A.ACCESS_KEYS[:2])), org=str(uuid4()))

    def raw(query, variables, *, read=False):
        response = session.post(base + (':executeGraphqlRead' if read else ':executeGraphql'),
                                json={'query': query, 'variables': variables}, timeout=30)
        body = response.json()
        assert response.status_code == 200, body
        return body

    values = {**scope.values, 'parent': scope.targets[0].parent}
    # Every synthetic target has the committed Geology parent, or is the Geology department row itself.
    assert all(target.parent == values['parent'] or (target.parent is None and target.id == values['parent'])
               for target in scope.targets)
    fields = [
        'organization_insert(data: {id: $org, name: "Synthetic access museum"})',
        'parent: collection_insert(data: {organizationId: $org, id: $parent, name: "Geology"})',
        'insects: collection_insert(data: {organizationId: $org, id: $insects, name: "Insects"})',
    ]
    for i, target in enumerate(scope.targets):
        if target.parent is None:
            continue  # The Geology row seeded above.
        fields.append(f'c{i}: collection_insert(data: {{organizationId: $org, id: $c{i}, '
                      f'parentId: $parent, name: "{target.name}"}})')
    for who in scope.identities:
        role, sensitive = ('operator', 'false') if who == 'worker' else ('admin', 'true')
        fields.extend([
            f'{who}Org: organizationMember_insert(data: {{organizationId: $org, uid: ${who}, active: true}})',
            f'{who}Insects: collectionMember_insert(data: {{organizationId: $org, collectionId: $insects, '
            f'uid: ${who}, active: true, role: "{role}", canViewSensitive: {sensitive}}})',
        ])
    values = {key: value for key, value in values.items() if '$' + key in ''.join(fields)}
    declarations = ', '.join(f'${key}: {"String" if key in scope.identities else "UUID"}!' for key in values)
    try:
        assert not raw('mutation SeedAccess(' + declarations + ') @transaction {\n' + '\n'.join(fields) + '\n}', values).get('errors')

        def read():
            result = raw(**A.read_request(scope), read=True)
            assert not result.get('errors'), result
            return result['data']

        yield scope, raw, read
    finally:
        session.close()


def test_real_grant_exact_rows_and_idempotent_rerun(lab):
    scope, raw, read = lab
    before = read()
    request = A.missing_request(scope, before)
    result = raw(**request)
    assert not result.get('errors'), result
    after = read()
    for i in range(2):
        for who in scope.identities:
            assert after[f'm{i}_{who}'] == A.wanted(who)
    assert all(after[key] == value for key, value in before.items() if not key.startswith('m'))
    assert A.missing_request(scope, after) is None
    assert raw(**request).get('errors')  # A stale duplicate cannot rewrite any row.
    assert read() == after


def test_real_precondition_race_rolls_back_every_other_insert(lab):
    scope, raw, read = lab
    request = A.missing_request(scope, read())
    # Another writer inserts the LAST row after planning. Even an equal row must abort.
    change = '''mutation Race($org: UUID!, $c1: UUID!, $worker: String!) {
      collectionMember_insert(data: {organizationId: $org, collectionId: $c1, uid: $worker,
        active: true, role: "operator", canViewSensitive: false})
    }'''
    used = set(re.findall(r'\$(\w+)', change))
    result = raw(change, {key: value for key, value in scope.values.items() if key in used})
    assert not result.get('errors'), result
    before = deepcopy(read())
    result = raw(**request)
    assert result.get('errors'), result
    assert read() == before
    assert before['m1_worker'] == A.OPERATOR
    assert all(before[f'm{i}_{who}'] is None for i in range(2) for who in scope.identities
               if (i, who) != (1, 'worker'))


def test_real_later_insert_failure_rolls_back_earlier_inserts(lab):
    """Prove @transaction itself: every precondition passes, earlier inserts run, then the last one fails."""
    scope, raw, read = lab
    request = A.missing_request(scope, read())
    guard = ('  m1_worker: collectionMember(key: {organizationId: $org, collectionId: $c1, uid: $worker})\n'
             '      @check(expr: "this == null")')
    assert request['query'].count(guard) == 1
    # Drop only the last row's guard, so the redacted query passes and the failure comes from the last insert.
    tampered = dict(request, query=request['query'].replace(
        guard, '  m1_worker: collectionMember(key: {organizationId: $org, collectionId: $c1, uid: $worker})'))
    assert tampered['query'].index('insert1_worker:') > tampered['query'].index('insert0_owner:')
    race = '''mutation Race($org: UUID!, $c1: UUID!, $worker: String!) {
      collectionMember_insert(data: {organizationId: $org, collectionId: $c1, uid: $worker,
        active: true, role: "operator", canViewSensitive: false})
    }'''
    used = set(re.findall(r'\$(\w+)', race))
    assert not raw(race, {key: value for key, value in scope.values.items() if key in used}).get('errors')
    before = deepcopy(read())
    result = raw(**tampered)
    assert result.get('errors'), result
    assert read() == before
    assert all(before[f'm{i}_{who}'] is None for i in range(2) for who in scope.identities
               if (i, who) != (1, 'worker'))


def test_real_revocation_of_a_matching_row_aborts_every_grant(lab):
    scope, raw, read = lab
    seed = '''mutation Seed($org: UUID!, $c0: UUID!, $owner: String!) {
      collectionMember_insert(data: {organizationId: $org, collectionId: $c0, uid: $owner,
        active: true, role: "admin", canViewSensitive: true})
    }'''
    pick = lambda text: {key: value for key, value in scope.values.items() if key in set(re.findall(r'\$(\w+)', text))}
    assert not raw(seed, pick(seed)).get('errors')
    planned = read()
    assert planned['m0_owner'] == A.ADMIN
    request = A.missing_request(scope, planned)
    assert 'insert0_owner:' not in request['query'] and 'insert1_owner:' in request['query']
    # An administrator revokes the matching row after planning.
    revoke = '''mutation Revoke($org: UUID!, $c0: UUID!, $owner: String!) {
      collectionMember_update(key: {organizationId: $org, collectionId: $c0, uid: $owner}, data: {active: false})
    }'''
    assert not raw(revoke, pick(revoke)).get('errors')
    before = deepcopy(read())
    assert before['m0_owner']['active'] is False
    result = raw(**request)
    assert result.get('errors'), result
    assert read() == before
    assert all(before[f'm{i}_{who}'] is None for i in range(2) for who in scope.identities if (i, who) != (0, 'owner'))


@pytest.mark.parametrize('lab', [('fossil-invertebrates', 'geology')], indirect=True)
def test_real_geology_department_root_is_granted_and_must_stay_a_root(lab):
    """Economic Geology and Meteorites sits on the Geology department row, whose parentId is null."""
    scope, raw, read = lab
    assert [target.parent is None for target in scope.targets] == [False, True]
    planned = read()
    assert planned['c1']['parentId'] is None
    request = A.missing_request(scope, planned)
    assert 'this.parentId == null' in request['query'] and '$p1' not in request['query']
    # A parent given to the Geology row after planning must abort the whole grant in the engine itself.
    move = '''mutation Move($org: UUID!, $c1: UUID!, $insects: UUID!) {
      collection_update(key: {organizationId: $org, id: $c1}, data: {parentId: $insects})
    }'''
    pick = lambda text: {key: value for key, value in scope.values.items() if key in set(re.findall(r'\$(\w+)', text))}
    assert not raw(move, pick(move)).get('errors')
    moved = deepcopy(read())
    assert raw(**request).get('errors')
    assert read() == moved
    with pytest.raises(A.Problem, match='collection prerequisites differ: geology'):
        A.missing_request(scope, moved)
    back = move.replace('Move(', 'Back(').replace(', $insects: UUID!', '').replace('parentId: $insects', 'parentId: null')
    assert not raw(back, pick(back)).get('errors')
    assert read() == planned
    assert not raw(**request).get('errors')
    after = read()
    for i in range(2):
        for who in scope.identities:
            assert after[f'm{i}_{who}'] == A.wanted(who)
    assert A.missing_request(scope, after) is None
