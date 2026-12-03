"""Bounded, missing-only collection access. Helpers and request builders do no I/O.

Private identifiers come only from the validated bootstrap inputs and worker secret.
Existing memberships are never updated, reactivated or deleted.
"""
from dataclasses import dataclass, replace
import json
from uuid import UUID

import intake_e2e_bootstrap as intake

# Owner ruling, 2026-12-03: "We already have support on UI with dropdowns etc. you can enable it for my account as I am the only one testing and using it"
ACCESS_KEYS = ("fossil-invertebrates", "paleobotany", "fossil-vertebrates", "birds", "fishes",
               "amphibians-and-reptiles", "invertebrate-zoology", "mammals")
ADMIN = {'active': True, 'role': 'admin', 'canViewSensitive': True}
OPERATOR = {'active': True, 'role': 'operator', 'canViewSensitive': False}
SECOND_OMITTED = 'bootstrap: collection access second sign-in not eligible, left out'


class Problem(ValueError):
    """Only a fixed problem kind and committed public keys may enter the log."""

    def __init__(self, kind, keys):
        super().__init__(f'collection access {kind}: {", ".join(keys)}')


@dataclass(frozen=True)
class Target:
    key: str
    id: str
    name: str
    parent: str


@dataclass(frozen=True)
class Access:
    org: str
    insects: str
    owner: str
    worker: str
    targets: tuple[Target, ...]
    second: str | None = None

    @property
    def keys(self):
        return tuple(target.key for target in self.targets)

    @property
    def identities(self):
        return ('owner', 'second', 'worker') if self.second is not None else ('owner', 'worker')

    @property
    def values(self):
        return {'org': self.org, 'insects': self.insects,
                **{who: getattr(self, who) for who in self.identities},
                **{f'c{i}': target.id for i, target in enumerate(self.targets)}}


def ready_keys(registry):
    """Never expose a member scope before its published processing policy is usable."""
    ready = []
    for key in ACCESS_KEYS:
        resolution = registry.resolve(key)
        profile = resolution.profile
        if resolution.status != 'selected' or profile is None or profile.processing is None:
            continue
        allowance = profile.processing.program_allowance
        if ((profile.harness_route or profile.institutional_policy_approved)
                and allowance is not None and allowance.ledger_collection == 'insects'):
            ready.append(key)
    return tuple(ready)


def served_keys(keys, registry, deployed):
    """Keep the ready keys whose profile the serving API already has.

    The data release runs before the runtime release of the same commit, so the API still serves the previous
    registry while this step runs. ``deployed`` is the published.json content of the commit the API reports.
    A key counts only if that file maps it to the same profile id and version and carries an identical profile
    entry; published versions cannot be replaced, so equal entries mean the API serves this exact profile.
    """
    mappings = deployed.get('mappings') if isinstance(deployed, dict) else None
    entries = deployed.get('profiles') if isinstance(deployed, dict) else None
    if not isinstance(mappings, list) or not isinstance(entries, list):
        return ()
    served = []
    for key in keys:
        profile = registry.resolve(key).profile
        if profile is None:
            continue
        mapping = {'collection_id': key, 'profile_id': profile.id, 'profile_version': profile.version}
        entry = [e for e in entries if isinstance(e, dict)
                 and (e.get('id'), e.get('version')) == (profile.id, profile.version)]
        if mappings.count(mapping) != 1 or len(entry) != 1:
            continue
        try:
            same = type(profile).model_validate(entry[0]).model_dump(mode='json') == profile.model_dump(mode='json')
        except ValueError:
            same = False
        if same:
            served.append(key)
    return tuple(served)


def variables(owner_payload, intake_encoded, worker, prepared, keys):
    """Regenerate the artifact before trusting any private identity or hierarchy row."""
    keys = tuple(keys)
    if not keys or len(set(keys)) != len(keys) or any(key not in ACCESS_KEYS for key in keys):
        raise ValueError('Collection access requires distinct allow-listed keys')
    try:
        approved = prepared._approved_hierarchy(owner_payload, owner_payload.get('artifact_sha256'))
        hierarchy = approved['hierarchy']
        if hierarchy['admin_collection_key'] != 'insects':
            raise ValueError
        values = approved['request']['variables']
        nodes = {node['key']: node for node in hierarchy['collections']}
        access = Access(org=str(UUID(values['organizationId'])), insects=str(UUID(values['collectionId'])),
                        owner=intake.uid(values['uid']), worker=intake.uid(worker), targets=tuple(
                            Target(key, str(UUID(nodes[key]['id'])), nodes[key]['name'],
                                   str(UUID(nodes[nodes[key]['parent']]['id']))) for key in keys))
    except (ValueError, TypeError, KeyError, AttributeError, OSError):
        raise Problem('artifact or identity validation failed', keys) from None
    second = None
    try:
        candidate = intake.parse(intake_encoded)
        if candidate['organization_id'] == access.org and candidate['parent_collection_id'] == access.insects:
            second = candidate['tester_uid']
    except ValueError:
        pass
    identities = [access.owner, access.worker] + ([second] if second is not None else [])
    if len(set(identities)) != len(identities):
        raise Problem('identities are not distinct', keys)
    return replace(access, second=second)


def wanted(who):
    return OPERATOR if who == 'worker' else ADMIN


def row_matches(row, expected):
    # Use identity comparisons for booleans; malformed scalars must fail closed.
    return (isinstance(row, dict) and set(row) == set(expected)
            and row['active'] is True and row['role'] == expected['role']
            and row['canViewSensitive'] is expected['canViewSensitive'])


def eligible_second(access, live):
    """The optional identity must already hold the owner's exact live Insects grant."""
    organization = live.get('secondOrganization')
    if (access.second is not None and isinstance(organization, dict) and organization.get('active') is True
            and row_matches(live.get('secondInsects'), ADMIN)):
        return access
    return replace(access, second=None)


def _declarations(access):
    return ', '.join(['$org: UUID!', '$insects: UUID!']
                     + [f'${who}: String!' for who in access.identities]
                     + [f'$c{i}: UUID!' for i in range(len(access.targets))])


def _field(alias, table, key, fields, check=None):
    condition = '' if check is None else '\n      @check(expr: ' + json.dumps(check) + ')'
    return f'  {alias}: {table}(key: {{{key}}}){condition} {{ {fields} }}'


def _fields(access, *, checked=False, missing=()):
    fields = []
    for who in access.identities:
        fields.append(_field(f'{who}Organization', 'organizationMember', f'organizationId: $org, uid: ${who}',
                             'active', 'this.active == true' if checked else None))
        expected = wanted(who)
        check = ("this.active == true && this.role == '" + expected['role']
                 + "' && this.canViewSensitive == " + str(expected['canViewSensitive']).lower())
        fields.append(_field(f'{who}Insects', 'collectionMember',
                             f'organizationId: $org, collectionId: $insects, uid: ${who}',
                             'active role canViewSensitive', check if checked else None))
    for i, target in enumerate(access.targets):
        check = f'this.name == {json.dumps(target.name)} && this.parentId == vars.p{i} && this.kind == null'
        fields.append(_field(f'c{i}', 'collection', f'organizationId: $org, id: $c{i}',
                             'id name parentId kind', check if checked else None))
        for who in access.identities:
            # Guard equal rows too: a revocation during planning must abort the whole grant.
            expected = wanted(who)
            check = ('this == null' if (i, who) in missing else
                     "this.active == true && this.role == '" + expected['role']
                     + "' && this.canViewSensitive == " + str(expected['canViewSensitive']).lower())
            fields.append(_field(f'm{i}_{who}', 'collectionMember',
                                 f'organizationId: $org, collectionId: $c{i}, uid: ${who}',
                                 'active role canViewSensitive', check if checked else None))
    return '\n'.join(fields)


def read_request(access):
    return {'query': 'query ReadCollectionAccess(' + _declarations(access) + ') {\n'
            + _fields(access) + '\n}', 'variables': access.values}


def missing_request(access, live):
    """Plan the complete bounded set before building a single transactional insert."""
    for who in access.identities:
        organization = live.get(f'{who}Organization')
        if not isinstance(organization, dict) or organization.get('active') is not True:
            raise Problem('organization membership differs', access.keys)
        if not row_matches(live.get(f'{who}Insects'), wanted(who)):
            raise Problem('Insects membership differs', access.keys)
    missing, collections, conflicts = [], [], []
    for i, target in enumerate(access.targets):
        try:
            row = live[f'c{i}']
            if (str(UUID(row['id'])) != target.id or row['name'] != target.name
                    or str(UUID(row['parentId'])) != target.parent or row['kind'] is not None):
                raise ValueError
        except (ValueError, TypeError, KeyError, AttributeError):
            collections.append(target.key)
        for who in access.identities:
            alias = f'm{i}_{who}'
            if alias not in live:
                conflicts.append(target.key)
            elif live[alias] is None:
                missing.append((i, who))
            elif not row_matches(live[alias], wanted(who)):
                conflicts.append(target.key)
    if collections:
        raise Problem('collection prerequisites differ', tuple(dict.fromkeys(collections)))
    if conflicts:
        raise Problem('existing memberships differ', tuple(dict.fromkeys(conflicts)))
    if not missing:
        return None
    fields = []
    for i, who in missing:
        expected = wanted(who)
        fields.append(f'  insert{i}_{who}: collectionMember_insert(data: {{organizationId: $org, '
                      f'collectionId: $c{i}, uid: ${who}, active: true, role: "{expected["role"]}", '
                      f'canViewSensitive: {str(expected["canViewSensitive"]).lower()}}})')
    return {'query': 'mutation GrantCollectionAccess(' + _declarations(access)
            + ''.join(f', $p{i}: UUID!' for i in range(len(access.targets))) + ') @transaction {\n'
            + '  query @redact {\n' + _fields(access, checked=True, missing=missing)
            + '\n  }\n' + '\n'.join(fields) + '\n}',
            'variables': {**access.values, **{f'p{i}': target.parent for i, target in enumerate(access.targets)}}}
