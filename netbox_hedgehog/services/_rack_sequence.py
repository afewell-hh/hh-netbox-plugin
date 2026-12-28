"""Private #827 sequence comparison for the version-one R2 history samples.

Fold the ordered events, then require agreement with separately supplied
projections and creation observations. Nothing here obtains authority, proves
creation, evaluates a complete physical manifest or permits a write or export.
A cleared hold concerns this history only. No database or job dependencies.
"""
from uuid import UUID


class _Invalid(Exception):
    """The supplied sequence cannot establish a unique, consistent history."""


def _require(condition):
    if not condition:
        raise _Invalid


def _fields(row, names):
    _require(type(row) is dict and row.keys() == set(names.split()))


def _same(left, right):
    # Python equality alone would accept a boolean for a revision, count or ID.
    if type(left) is not type(right):
        return False
    if type(left) is dict:
        return left.keys() == right.keys() and all(_same(left[k], right[k]) for k in left)
    if type(left) is list:
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    return left == right


def _id(value):
    _require(type(value) is int and 0 < value < 2**63)
    return value


def _uuid(value):
    _require(type(value) is str and len(value) == 36)
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise _Invalid from exc
    _require(parsed.int and str(parsed) == value)
    return value


def _job(job):
    _fields(job, 'pk queue')
    _id(job['pk'])
    _uuid(job['queue'])


def _scope(scope):
    _fields(scope, 'connection nic index fabric leaf zone')
    _id(scope['connection'])
    _require(type(scope['index']) is int and scope['index'] >= 0)
    for key in ('nic', 'fabric', 'leaf', 'zone'):
        _require(type(scope[key]) is str and scope[key].strip())


def _payload(payload, plan):
    _fields(payload, 'version plan actor request route revision head base design destination decision')
    _require(_id(payload['version']) == 1 and _id(payload['plan']) == plan)
    _id(payload['actor'])
    _uuid(payload['request'])
    _require(payload['route'] in ('sync', 'async'))
    _require(type(payload['revision']) is int and payload['revision'] >= 0)
    for key in ('head', 'base', 'decision'):
        if payload[key] is not None:
            _uuid(payload[key])
    site = payload['destination']
    _fields(site, 'id slug')
    _id(site['id'])
    _require(type(site['slug']) is str and site['slug'].strip())
    design = payload['design']
    _fields(design, 'case mode scope pairs')
    _scope(design['scope'])
    _require(design['case'] == 'R2' and design['mode'] in ('local', 'pooled'))
    pairs = design['pairs']
    _require(type(pairs) is list and pairs)
    ports = set()
    for pair in pairs:
        _require(type(pair) is list and len(pair) == 2)
        for port in pair:
            _require(type(port) is str and '/' in port and port not in ports)
            ports.add(port)


def _check_query(plan, query):
    """Refuse unbound probes before examining any history."""
    _id(plan)
    if query is None:
        return
    _require(type(query) is dict)
    kind = query.get('kind')
    if kind == 'submit':
        _fields(query, 'kind binding payload')
        payload = query['payload']
        _payload(payload, plan)
        _require(_same(query['binding'], dict(plan=plan, route=payload['route'])))
    elif kind == 'delivery':
        _fields(query, 'kind plan actor attempt base job')
        _require(_id(query['plan']) == plan)
        _id(query['actor'])
        _uuid(query['attempt'])
        if query['base'] is not None:
            _uuid(query['base'])
        if query['job'] is not None:
            _job(query['job'])
    elif kind == 'form':
        _fields(query, 'kind plan state generation event revision')
        _require(_id(query['plan']) == plan)
        _id(query['state'])
        _id(query['revision'])
        _uuid(query['generation'])
        _uuid(query['event'])
    else:
        raise _Invalid


# Only these status edges are legal. Sync has no committed intermediate state.
_ASYNC = {
    'queued': ('running', 'failed', 'uncertain', 'retired'),
    'running': ('success', 'failed', 'uncertain', 'retired'),
    'uncertain': ('retired',),
}
_EVENT = 'version plan revision id previous kind '


class _History:
    def __init__(self, plan):
        self.plan = plan
        self.revision = 0
        self.last_event = None
        self.events = set()
        self.attempts = {}
        self.requests = {}
        self.jobs = set()
        self.queues = set()
        self.active = self.latest = None
        self.decisions = {}
        self.choice = self.closure = None
        self.receipt = self.generation = None
        self.generations = set()
        self.created = {key: set() for key in ('devices', 'racks', 'cables')}
        self.observations = []

    def _current_base(self, payload):
        return (payload['head'] == self.last_event and payload['revision'] == self.revision
                and payload['base'] == self.generation and payload['decision'] == self.choice)

    def _admit(self, event):
        _fields(event, _EVENT + 'attempt payload job')
        key, payload, job = _uuid(event['attempt']), event['payload'], event['job']
        _payload(payload, self.plan)
        _require(self.active is None and key not in self.attempts and payload['request'] not in self.requests)
        _require(self._current_base(payload))
        # Only the first local-to-pooled transition via opt-out is modelled.
        _require((payload['design']['mode'] == 'pooled') == (self.choice is not None))
        if self.receipt:
            _require(_same(payload['destination'], self.receipt['site']))
            if self.choice:
                _require(_same(payload['design']['scope'], self.decisions[self.choice]['scope']))
        if payload['route'] == 'async':
            _job(job)
            _require(job['pk'] not in self.jobs and job['queue'] not in self.queues)
            self.jobs.add(job['pk'])
            self.queues.add(job['queue'])
            status = 'queued'
        else:
            _require(job is None)
            status = 'running'
        row = dict(plan=self.plan, attempt=key, payload=payload, job=job, status=status)
        self.attempts[key] = self.requests[payload['request']] = row
        self.latest = self.active = key

    def _opt_out(self, event):
        _fields(event, _EVENT + 'decision')
        _require(self.active is None and self.choice is None and self.receipt is not None)
        choice = event['decision']
        _fields(choice, 'id plan generation actor scope revision closed')
        key = _uuid(choice['id'])
        _id(choice['actor'])
        _require(key not in self.decisions and choice['closed'] is False)
        _require(_id(choice['plan']) == self.plan and choice['generation'] == self.generation)
        _require(_id(choice['revision']) == event['revision'])
        design = self.receipt['design']
        _require(design['mode'] == 'local' and _same(choice['scope'], design['scope']))
        self.decisions[key] = dict(choice)
        self.choice = key

    def _close(self, key, reason):
        _require(self.choice is not None and self.choice == key)
        self.decisions[key]['closed'] = True
        self.choice = None
        self.closure = reason

    def _accept(self, event, payload):
        _fields(event, _EVENT + ('attempt result consumed' if self.choice else 'attempt result'))
        result = event['result']
        _fields(result, 'plan state generation attempt event design site used devices racks cables')
        generation = _uuid(result['generation'])
        _require(generation not in self.generations and _id(result['plan']) == self.plan)
        _require(result['attempt'] == self.active and result['event'] == event['id'])
        _require(_same(result['design'], payload['design']) and _same(result['site'], payload['destination']))
        state = _id(result['state'])
        _require(self.receipt is None or self.receipt['state'] == state)
        _require(type(result['cables']) is list and len(result['design']['pairs']) == len(result['cables']))
        observed = dict(plan=self.plan, attempt=self.active, generation=generation, before=self.generation,
                        site=result['site']['id'], used=_id(result['used']), pairs=result['design']['pairs'])
        for name, previous in self.created.items():
            ids = result[name]
            _require(type(ids) is list and (ids or name == 'racks'))
            for pk in ids:
                _require(_id(pk) not in previous)
                previous.add(pk)
            observed[name] = ids
        # These are the two version-one R2 samples, not a sizing algorithm.
        # Agreement between sources alone cannot establish sample completeness.
        counts = (len(result['racks']), len(result['devices']), result['used'], len(result['cables']))
        expected = (3, 15, 30, 22) if result['design']['mode'] == 'local' else (0, 14, 26, 20)
        _require(counts == expected)
        self.observations.append(observed)
        self.generations.add(generation)
        self.receipt, self.generation = result, generation
        if self.choice:
            self._close(event['consumed'], 'consumed')

    def _transition(self, event, kind):
        _require(self.active is not None and event.get('attempt') == self.active)
        row = self.attempts[self.active]
        if row['job'] is None:
            _require(kind == 'success')
        else:
            _require(kind in _ASYNC[row['status']])
        if kind == 'success':
            self._accept(event, row['payload'])
        else:
            _fields(event, _EVENT + 'attempt')
        row['status'] = 'succeeded' if kind == 'success' else kind
        if row['status'] not in _ASYNC:
            self.active = None

    def replay(self, events):
        _require(type(events) is list)
        for event in events:
            _require(type(event) is dict and _id(event.get('version')) == 1)
            _require(_id(event.get('plan')) == self.plan and _id(event.get('revision')) == self.revision + 1)
            key = _uuid(event.get('id'))
            _require(key not in self.events and 'previous' in event and event['previous'] == self.last_event)
            kind = event.get('kind')
            if kind == 'admit':
                self._admit(event)
            elif kind == 'opt_out':
                self._opt_out(event)
            elif kind == 'invalidated':
                _fields(event, _EVENT + 'decision')
                _require(self.active is None)
                self._close(event['decision'], 'invalidated')
            else:
                self._transition(event, kind)
            self.events.add(key)
            self.last_event = key
            self.revision += 1
        if self.active:
            _require(self.attempts[self.active]['job'] is not None)

    def check(self, head, projections, observations):
        expected = dict(plan=self.plan, revision=self.revision, event=self.last_event,
                        generation=self.generation, latest=self.latest, active=self.active, decision=self.choice)
        _require(_same(head, expected if self.revision else None))
        state = None if not self.receipt else dict(plan=self.plan, pk=self.receipt['state'], generation=self.generation)
        _require(_same(projections, dict(state=state, receipt=self.receipt, attempts=list(self.attempts.values()),
                                         decisions=list(self.decisions.values()))))
        _require(_same(observations, self.observations))

    def _summary(self, draft, live_job):
        _fields(draft, 'scope policy placement')
        _require(draft['policy'] in ('', 'one-local') and type(draft['placement']) is bool)
        if draft['scope'] is not None:
            _scope(draft['scope'])
        if self.choice:
            _require(draft['policy'] == '' and _same(draft['scope'], self.decisions[self.choice]['scope']))
        if live_job is not None:
            _job(live_job)
        latest = self.attempts.get(self.latest)
        status = latest['status'] if latest else None
        evidence = 'empty'
        if self.receipt:
            design = self.receipt['design']
            local = design['mode'] == 'local'
            matches = (draft['policy'] == ('one-local' if local else '') and draft['placement'] == local
                       and _same(draft['scope'], design['scope']))
            evidence = 'consistent' if matches else 'design_changed'

        # A terminal Job row can outlive its owner. Only active work needs
        # a matching live Job, and its presence alone cannot resolve uncertainty.
        if self.active:
            unresolved = status == 'uncertain' or not _same(live_job, latest['job'])
            step = 'reconcile' if unresolved else 'busy'
        elif not self.receipt:
            step = 'verify_empty'
        elif self.choice:
            step = 'remove_placement' if draft['placement'] else 'fresh_admission'
        elif evidence == 'design_changed' and not draft['policy'] and local:
            step = 'require_decision'
        elif evidence == 'design_changed' or status in ('failed', 'retired'):
            step = 'fresh_admission'
        else:
            step = 'check_current'
        return dict(evidence=evidence, success=self.generation, latest=self.latest, status=status, active=self.active,
                    decision=self.choice, closure=self.closure, hold=step != 'check_current', next_step=step)

    def _submit(self, payload, draft):
        recorded = self.requests.get(payload['request'])
        if recorded:
            if not _same(recorded['payload'], payload):
                return 'conflict'
            return dict(recorded=payload['request'], status=recorded['status'])
        if not self._current_base(payload):
            return 'stale'
        if self.active:
            return 'busy'
        local = payload['design']['mode'] == 'local'
        if (local != (self.choice is None) or draft['placement'] != local
                or draft['policy'] != ('one-local' if local else '')
                or not _same(payload['design']['scope'], draft['scope'])
                or (self.receipt and not _same(payload['destination'], self.receipt['site']))):
            return 'stale'
        return 'fresh'

    def _delivery(self, query, step):
        row = self.attempts.get(query['attempt'])
        if not row or row['job'] is None:
            return 'stale'
        payload = row['payload']
        if (query['actor'] != payload['actor'] or query['base'] != payload['base']
                or not _same(query['job'], row['job'])):
            return 'stale'
        if self.receipt and row['attempt'] == self.receipt['attempt']:
            return 'completed'
        if row['attempt'] != self.active:
            return 'stale'
        if step == 'reconcile':
            return 'unresolved'
        return 'busy' if row['status'] == 'running' else 'verify_under_lock'

    def evaluate(self, draft, live_job, query):
        summary = self._summary(draft, live_job)
        disposition = None
        if query is not None:
            if query['kind'] == 'submit':
                disposition = self._submit(query['payload'], draft)
            elif query['kind'] == 'delivery':
                disposition = self._delivery(query, summary['next_step'])
            else:
                current = (not summary['hold'] and query['revision'] == self.revision
                           and all(query[k] == self.receipt[k] for k in ('state', 'generation', 'event')))
                disposition = 'check_scope' if current else 'reload'
        return dict(summary, disposition=disposition)


def evaluate(*, authorized=False, plan=None, query=None, **history):
    """Check the caller-supplied envelope before reading any sequence data."""
    if authorized is not True:
        return {'denied': True}
    try:
        _check_query(plan, query)
    except _Invalid:
        return {'denied': True}

    try:
        _fields(history, 'events head projections observations draft live_job')
        state = _History(plan)
        state.replay(history['events'])
        state.check(history['head'], history['projections'], history['observations'])
        return state.evaluate(history['draft'], history['live_job'], query)
    except _Invalid:
        return dict(evidence='unknown', success=None, latest=None, status=None, active=None,
                    decision=None, closure=None, hold=True, next_step='preserve', disposition=None)
