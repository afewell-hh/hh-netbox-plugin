"""#827 sequence contract, decisions 8137808616 and 8137845323.

Synthetic, JSON-shaped lifecycle inputs to services._rack_sequence.evaluate(**case).
No ORM, writer, real permissions or delivery. Physical details are represented by
R2 pairs and sample identity sets, not a substitute for the full manifest reader.
The server supplies binding and authorization separately from the presented key.
The result describes requirements, never permission to write or export.
"""
from contextlib import contextmanager
from copy import deepcopy
from importlib import import_module
import json
from unittest.mock import patch
from uuid import UUID

from django.db import connections
from django.db.transaction import on_commit
from django.test import SimpleTestCase

from netbox_hedgehog.jobs.device_generation import DeviceGenerationJob
from netbox_hedgehog.services import rack_transaction

from .rack_local_fixture import read_input
from .test_rack_local_contract import FRONTEND, LOCAL, MGMT_UPLINKS
from .test_rack_local_physical import POOLED_SEVEN


def uid(n):
    return str(UUID(int=n))


PLAN, OTHER, ACTOR, STATE = 827, 828, 17, 41
A, B, C, D = map(uid, (101, 102, 103, 104))  # attempts
GA, GC, GD = map(uid, (201, 203, 204))  # B never succeeds
FIRST, SECOND = uid(301), uid(302)
SITE = dict(id=7, slug='hedgehog')
SCOPE = dict(connection=51, nic='mgmt', index=0, fabric='management', leaf='l', zone='oob')
LOCAL_DESIGN = dict(case='R2', mode='local', scope=SCOPE, pairs=LOCAL + MGMT_UPLINKS + FRONTEND)
POOLED_DESIGN = dict(case='R2', mode='pooled', scope=SCOPE, pairs=POOLED_SEVEN + MGMT_UPLINKS[:4] + FRONTEND)


def request(key, revision, base, *, route='async', design=LOCAL_DESIGN, decision=None, plan=PLAN):
    return dict(version=1, plan=plan, actor=ACTOR, request=uid(key), route=route,
                revision=revision, head=uid(1000 + revision) if revision else None,
                base=base, design=design, destination=SITE, decision=decision)


RA = request(401, 0, None, route='sync')
RB = request(402, 2, GA)
RC = request(403, 5, GA)
RD = request(404, 5, GA, design=POOLED_DESIGN, decision=SECOND)
JOB_B = dict(pk=71, queue=uid(501))
JOB_C = dict(pk=72, queue=uid(502))
JOB_D = dict(pk=73, queue=uid(503))


def event(revision, kind, **facts):
    return dict(version=1, plan=PLAN, revision=revision, id=uid(1000 + revision),
                previous=uid(999 + revision) if revision > 1 else None, kind=kind, **facts)


def admit(revision, attempt, payload, job):
    return event(revision, 'admit', attempt=attempt, payload=payload, job=job)


def result(attempt, generation, revision, start, *, pooled=False):
    # Ranges stand for disjoint generated identifiers, not NetBox PK predictions.
    devices, used, cables, racks = (14, 26, 20, 0) if pooled else (15, 30, 22, 3)
    return dict(plan=PLAN, state=STATE, generation=generation, attempt=attempt, event=uid(1000 + revision),
                design=POOLED_DESIGN if pooled else LOCAL_DESIGN, site=SITE, used=used,
                devices=list(range(start, start + devices)), racks=list(range(start, start + racks)),
                cables=list(range(start, start + cables)))


RESULT_A = result(A, GA, 2, 100)
RESULT_C = result(C, GC, 8, 300)
RESULT_D = result(D, GD, 8, 400, pooled=True)
# Independent inputs. Never derive observations by looking at a receipt.
OBS_A = dict(plan=PLAN, attempt=A, generation=GA, before=None, site=7, used=30,
             pairs=LOCAL + MGMT_UPLINKS + FRONTEND,
             devices=list(range(100, 115)), racks=[100, 101, 102], cables=list(range(100, 122)))
OBS_C = dict(plan=PLAN, attempt=C, generation=GC, before=GA, site=7, used=30,
             pairs=LOCAL + MGMT_UPLINKS + FRONTEND,
             devices=list(range(300, 315)), racks=[300, 301, 302], cables=list(range(300, 322)))
OBS_D = dict(plan=PLAN, attempt=D, generation=GD, before=GA, site=7, used=26,
             pairs=POOLED_SEVEN + MGMT_UPLINKS[:4] + FRONTEND,
             devices=list(range(400, 414)), racks=[], cables=list(range(400, 420)))


def attempt_row(key, payload, job, status):
    return dict(plan=PLAN, attempt=key, payload=payload, job=job, status=status)


def history(revision, success, events, attempts, observations, *, active=None, job=None,
            decisions=(), live=None, policy='one-local', placement=True):
    # Detached trees, including when the same constant appears twice in one tree.
    # A mutation of the receipt must never rewrite its corresponding event.
    head = dict(plan=PLAN, revision=revision, event=uid(1000 + revision),
                generation=success['generation'] if success else None,
                latest=attempts[-1]['attempt'] if attempts else None, active=active, decision=live)
    state = None if not success else dict(plan=PLAN, pk=STATE, generation=success['generation'])
    projections = dict(state=state, receipt=success, attempts=attempts, decisions=decisions)
    return json.loads(json.dumps(dict(
        authorized=True, plan=PLAN, events=events, head=head if revision else None,
        projections=projections, observations=observations, live_job=job,
        draft=dict(scope=SCOPE, policy=policy, placement=placement), query=None,
    )))


A_EVENTS = [admit(1, A, RA, None), event(2, 'success', attempt=A, result=RESULT_A)]
A_ROW = attempt_row(A, RA, None, 'succeeded')
B_QUEUE = A_EVENTS + [admit(3, B, RB, JOB_B)]
B_UNCERTAIN = B_QUEUE + [event(4, 'uncertain', attempt=B)]
B_RETIRED = B_UNCERTAIN + [event(5, 'retired', attempt=B)]
B_FAILED = B_QUEUE + [event(4, 'running', attempt=B), event(5, 'failed', attempt=B)]
C_EVENTS = B_RETIRED + [admit(6, C, RC, JOB_C), event(7, 'running', attempt=C),
                        event(8, 'success', attempt=C, result=RESULT_C)]


def after_a():
    return history(2, RESULT_A, A_EVENTS, [A_ROW], [OBS_A])


def after_b(events, revision, status, *, active=None, job=None):
    return history(revision, RESULT_A, events, [A_ROW, attempt_row(B, RB, JOB_B, status)],
                   [OBS_A], active=active, job=job)


def after_c():
    return history(8, RESULT_C, C_EVENTS, [A_ROW, attempt_row(B, RB, JOB_B, 'retired'),
                                         attempt_row(C, RC, JOB_C, 'succeeded')], [OBS_A, OBS_C])


def choice(key, revision, closed=False):
    return dict(id=key, plan=PLAN, generation=GA, actor=ACTOR, scope=SCOPE, revision=revision, closed=closed)


BLANK = A_EVENTS + [event(3, 'opt_out', decision=choice(FIRST, 3))]
REOPT = BLANK + [event(4, 'invalidated', decision=FIRST)]
AGAIN = REOPT + [event(5, 'opt_out', decision=choice(SECOND, 5))]
CLOSED = choice(FIRST, 3, True)
OPEN = choice(SECOND, 5)


def second_blank():
    return history(5, RESULT_A, AGAIN, [A_ROW], [OBS_A], decisions=[CLOSED, OPEN],
                   live=SECOND, policy='', placement=False)


def after_d(status):
    # Consuming the choice and accepting the pooled result are one transition.
    prefix = AGAIN + [admit(6, D, RD, JOB_D)]
    rows = [A_ROW, attempt_row(D, RD, JOB_D, status)]
    if status == 'succeeded':
        events = prefix + [event(7, 'running', attempt=D),
                           event(8, 'success', attempt=D, result=RESULT_D, consumed=SECOND)]
        return history(8, RESULT_D, events, rows, [OBS_A, OBS_D],
                       decisions=[CLOSED, choice(SECOND, 5, True)], policy='', placement=False)
    transition = 'running' if status == 'failed' else 'uncertain'
    events = prefix + [event(7, transition, attempt=D), event(8, status, attempt=D)]
    return history(8, RESULT_A, events, rows, [OBS_A], decisions=[CLOSED, OPEN],
                   live=SECOND, policy='', placement=False)


# Expected answers are independent literals. "hold" is the history hold only.
# Clearing it does not enable any public output. No answer permits execution.
def answer(success, latest, status, *, active=None, decision=None, closure=None,
           evidence='consistent', hold=False, next_step='check_current', disposition=None):
    return dict(evidence=evidence, success=success, latest=latest, status=status, active=active,
                decision=decision, closure=closure, hold=hold, next_step=next_step, disposition=disposition)


OK_A = answer(GA, A, 'succeeded')
OK_C = answer(GC, C, 'succeeded')
FAILED = answer(GA, B, 'failed', hold=True, next_step='fresh_admission')
UNKNOWN = answer(None, None, None, evidence='unknown', hold=True, next_step='preserve')
DENIED = {'denied': True}


def probe(case, kind, **values):
    return dict(case, query=json.loads(json.dumps(dict(kind=kind, **values))))


def submit(case, payload, *, bound_plan=PLAN):
    return probe(case, 'submit', binding=dict(plan=bound_plan, route=payload['route']), payload=payload)


def deliver(case, **changes):
    facts = dict(plan=PLAN, actor=ACTOR, attempt=B, base=GA, job=JOB_B)
    return probe(case, 'delivery', **{**facts, **changes})


def changed(case, path, value):
    copy = deepcopy(case)
    parent = copy
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = value
    return copy


def lifecycle_cases():
    yield 'empty', history(0, None, [], [], []), answer(
        None, None, None, evidence='empty', hold=True, next_step='verify_empty')
    yield 'first', after_a(), OK_A
    sync = history(1, None, A_EVENTS[:1], [attempt_row(A, RA, None, 'running')], [], active=A)
    yield 'persisted-sync-running', sync, UNKNOWN
    first = request(405, 0, None)
    queued = history(1, None, [admit(1, B, first, JOB_B)], [attempt_row(B, first, JOB_B, 'queued')],
                     [], active=B, job=JOB_B)
    yield 'queued-without-success', queued, answer(None, B, 'queued', active=B, evidence='empty',
                                                  hold=True, next_step='busy')
    pending = after_b(B_QUEUE, 3, 'queued', active=B, job=JOB_B)
    busy = answer(GA, B, 'queued', active=B, hold=True, next_step='busy')
    yield 'queued', pending, busy
    yield 'matching-delivery', deliver(pending), dict(busy, disposition='verify_under_lock')
    yield 'revoked-delivery', dict(deliver(pending), authorized=False), DENIED
    for field, value in [('actor', 18), ('base', GC), ('attempt', C), ('plan', OTHER),
                         ('job', dict(JOB_B, pk=72)), ('job', dict(JOB_B, queue=uid(502)))]:
        label = 'queue' if field == 'job' and value['pk'] == 71 else field
        yield 'wrong-delivery-' + label, deliver(pending, **{field: value}), (
            DENIED if field == 'plan' else dict(busy, disposition='stale'))
    lost = after_b(B_QUEUE, 3, 'queued', active=B)
    reconcile = answer(GA, B, 'queued', active=B, hold=True, next_step='reconcile')
    yield 'missing-job', lost, reconcile
    yield 'late-while-missing', deliver(lost), dict(reconcile, disposition='unresolved')
    yield 'job-pk-reused', dict(lost, live_job=dict(JOB_B, queue=uid(599))), reconcile
    yield 'running', after_b(B_QUEUE + [event(4, 'running', attempt=B)], 4, 'running', active=B, job=JOB_B), (
        answer(GA, B, 'running', active=B, hold=True, next_step='busy'))
    yield 'uncertain', after_b(B_UNCERTAIN, 4, 'uncertain', active=B, job=JOB_B), (
        answer(GA, B, 'uncertain', active=B, hold=True, next_step='reconcile'))
    yield 'retired', after_b(B_RETIRED, 5, 'retired'), answer(
        GA, B, 'retired', hold=True, next_step='fresh_admission')
    yield 'failed', after_b(B_FAILED, 5, 'failed'), FAILED
    yield 'same-design-new-generation', after_c(), OK_C
    yield 'late-a', deliver(after_c(), attempt=A, base=None, job=None), dict(OK_C, disposition='stale')
    yield 'late-b', deliver(after_c()), dict(OK_C, disposition='stale')
    yield 'duplicate-c', deliver(after_c(), attempt=C, job=JOB_C), dict(OK_C, disposition='completed')


def request_cases():
    replay = submit(after_c(), RC)
    for label, auth in [('revoked', False), ('null', None), ('number', 1), ('string', 'true')]:
        yield label, dict(replay, authorized=auth), DENIED
    omitted = deepcopy(replay)
    del omitted['authorized']
    yield 'default-deny', omitted, DENIED
    yield 'wrong-envelope', submit(after_c(), RC, bound_plan=OTHER), DENIED
    yield 'wrong-route', changed(replay, ('query', 'binding', 'route'), 'sync'), DENIED
    yield 'bare-key', probe(after_c(), 'submit', request=uid(403)), DENIED
    foreign = history(0, None, [], [], [])
    foreign['plan'] = OTHER
    yield 'plan-a-envelope-on-b', submit(foreign, RA), DENIED
    issued = request(401, 0, None, route='sync', plan=OTHER)
    yield 'independent-plan-same-key', submit(foreign, issued, bound_plan=OTHER), answer(
        None, None, None, evidence='empty', hold=True, next_step='verify_empty', disposition='fresh')
    for label, payload, outcome in [('a', RA, 'succeeded'), ('b', RB, 'retired'), ('c', RC, 'succeeded')]:
        yield 'replay-' + label, submit(after_c(), payload), dict(
            OK_C, disposition=dict(recorded=payload['request'], status=outcome))
    for field, value in [('actor', 18), ('revision', 4), ('head', uid(1004)), ('base', GC),
                         ('destination', dict(SITE, id=8)), ('design', dict(LOCAL_DESIGN, scope=dict(SCOPE, index=1)))]:
        yield 'conflict-' + field, submit(after_c(), dict(RC, **{field: value})), dict(OK_C, disposition='conflict')
    yield 'stale-base', submit(after_c(), request(411, 8, GA)), dict(OK_C, disposition='stale')
    yield 'fresh-repeat', submit(after_c(), request(412, 8, GC)), dict(OK_C, disposition='fresh')
    failed = after_b(B_FAILED, 5, 'failed')
    yield 'stale-after-failure', submit(failed, request(413, 2, GA)), dict(FAILED, disposition='stale')
    yield 'new-after-failure', submit(failed, request(414, 5, GA)), dict(FAILED, disposition='fresh')
    yield 'exact-failure', submit(failed, RB), dict(FAILED, disposition=dict(recorded=uid(402), status='failed'))
    for label, generation, revision, outcome in [
        ('current', GC, 8, 'check_scope'), ('generation', GA, 8, 'reload'),
        ('revision', GC, 2, 'reload'), ('both', GA, 2, 'reload'),
    ]:
        form = probe(after_c(), 'form', plan=PLAN, state=STATE, generation=generation,
                     event=uid(1008), revision=revision)
        yield 'form-' + label, form, dict(OK_C, disposition=outcome)
        if label == 'current':
            yield 'revoked-form', dict(form, authorized=False), DENIED
    yield 'form-old-event', probe(after_c(), 'form', plan=PLAN, state=STATE, generation=GC,
                                  event=uid(1002), revision=8), dict(OK_C, disposition='reload')


def decision_cases():
    first = history(3, RESULT_A, BLANK, [A_ROW], [OBS_A], decisions=[choice(FIRST, 3)], live=FIRST, policy='')
    yield 'policy-only-blank', first, answer(GA, A, 'succeeded', decision=FIRST, evidence='design_changed',
                                             hold=True, next_step='remove_placement')
    reopt = history(4, RESULT_A, REOPT, [A_ROW], [OBS_A], decisions=[CLOSED])
    yield 're-opt-in', reopt, dict(OK_A, closure='invalidated')
    live = answer(GA, A, 'succeeded', decision=SECOND, closure='invalidated', evidence='design_changed',
                  hold=True, next_step='fresh_admission')
    yield 'second-blank', second_blank(), live
    yield 'spent-decision', submit(second_blank(), dict(RD, decision=FIRST)), dict(live, disposition='stale')
    yield 'fresh-decision', submit(second_blank(), RD), dict(live, disposition='fresh')
    for status in ('failed', 'retired'):
        yield 'choice-survives-' + status, after_d(status), dict(live, latest=D, status=status)
    yield 'consumed', after_d('succeeded'), answer(GD, D, 'succeeded', closure='consumed')
    yield 'no-decision', dict(after_a(), draft=dict(scope=SCOPE, policy='', placement=False)), answer(
        GA, A, 'succeeded', evidence='design_changed', hold=True, next_step='require_decision')
    for label, path, value in [
        ('subject-removed', ('draft', 'scope'), None),
        ('changed-subject', ('draft', 'scope', 'connection'), 52),
        ('changed-zone', ('draft', 'scope', 'zone'), 'server'),
        ('no-longer-blank', ('draft', 'policy'), 'one-local'),
        ('other-generation', ('events', 4, 'decision', 'generation'), GC),
        ('wrong-choice', ('head', 'decision'), FIRST),
        ('double-live', ('projections', 'decisions', 0, 'closed'), False),
    ]:
        yield label, changed(second_blank(), path, value), UNKNOWN


def broken_cases():
    # Mutate one evidence class at a time. Never rebuild the independent side.
    for label, path, value in [
        ('unsupported-version', ('events', 0, 'version'), 2),
        ('boolean-version', ('events', 0, 'version'), True),
        ('wrong-owner', ('events', 6, 'attempt'), B),
        ('fork', ('events', 6, 'previous'), uid(1005)),
        ('foreign-predecessor', ('events', 3, 'plan'), OTHER),
        ('duplicate-result', ('events', 7, 'result', 'generation'), GA),
        # Keep C's success intact. Only the preceding running -> uncertain differs.
        ('late-success', ('events', 6, 'kind'), 'uncertain'),
        ('duplicate-attempt', ('events', 5, 'attempt'), B),
        ('wrong-state-pk', ('projections', 'state', 'pk'), 42),
        ('wrong-observed-plan', ('observations', 1, 'plan'), OTHER),
        ('wrong-observed-site', ('observations', 1, 'site'), 8),
        ('wrong-observed-used', ('observations', 1, 'used'), 29),
        ('wrong-receipt-used', ('projections', 'receipt', 'used'), 29),
        ('wrong-head', ('head', 'event'), uid(1007)),
        ('wrong-revision', ('head', 'revision'), 7),
        ('wrong-active', ('head', 'active'), B),
        ('wrong-latest', ('head', 'latest'), B),
        ('wrong-success', ('head', 'generation'), GA),
        ('missing-state', ('projections', 'state'), None),
        ('missing-receipt', ('projections', 'receipt'), None),
        ('swapped-job', ('projections', 'attempts', 2, 'job'), JOB_B),
        ('changed-request', ('projections', 'attempts', 2, 'payload', 'request'), uid(502)),
        ('missing-origin', ('observations',), []),
        ('missing-first-origin', ('observations',), [OBS_C]),
        ('wrong-observer-base', ('observations', 1, 'before'), None),
        ('stolen-device', ('observations', 1, 'devices', 0), 100),
        ('missing-rack', ('observations', 1, 'racks'), [300, 301]),
        ('duplicate-cable', ('observations', 1, 'cables', 0), 301),
    ]:
        yield label, changed(after_c(), path, value), UNKNOWN

    # Keep both ends and the total. Only the observation swaps hosts 6 and 7.
    swapped = after_c()
    pairs = swapped['observations'][1]['pairs']
    pairs[5][1], pairs[6][1] = pairs[6][1], pairs[5][1]
    yield 'swapped-observed-pairs', swapped, UNKNOWN

    base = after_c()
    events = base['events']
    for label, stream in [
        ('missing-tail', events[:-1]), ('missing-middle', events[:3] + events[4:]),
        ('extra-tail', events + [event(9, 'failed', attempt=C)]),
        ('reordered', events[:3] + [events[4], events[3]] + events[5:]),
    ]:
        yield label, dict(base, events=stream), UNKNOWN

    rewritten = after_c()
    for key in ('state', 'receipt'):
        rewritten['projections'][key]['generation'] = uid(299)
    yield 'reciprocal-rewrite', rewritten, UNKNOWN
    yield 'corrupt-exact-replay', submit(rewritten, RC), UNKNOWN
    yield 'unauthorized-corruption', dict(submit(rewritten, RC), authorized=False), DENIED

    # Clone all plan-bearing records. The request target and independent
    # creation observations stay with the original plan. Rewriting every
    # trusted input together is indistinguishable and outside this contract.
    def clone(value):
        if isinstance(value, list):
            return [clone(v) for v in value]
        if isinstance(value, dict):
            return {k: OTHER if k == 'plan' else clone(v) for k, v in value.items()}
        return value

    yield 'foreign-clone', dict(clone(base), plan=PLAN, observations=base['observations']), UNKNOWN


def transition_cases():
    # Preserve all ownership and outcome facts. Only the edge into success
    # changes. In the shortened queue case renumber the result and head too.
    for prior in ('failed', 'retired'):
        yield prior + '-to-success', changed(after_c(), ('events', 6, 'kind'), prior), UNKNOWN
    early = after_c()
    early['events'].pop(6)
    early['events'][-1].update(revision=7, id=uid(1007), previous=uid(1006))
    early['events'][-1]['result']['event'] = uid(1007)
    early['head'].update(revision=7, event=uid(1007))
    early['projections']['receipt']['event'] = uid(1007)
    yield 'queued-to-success', early, UNKNOWN
    resumed = B_RETIRED + [event(6, 'running', attempt=B)]
    yield 'retired-to-running', after_b(resumed, 6, 'running', active=B, job=JOB_B), UNKNOWN
    for status in ('queued', 'uncertain'):
        events = A_EVENTS[:1] + [event(2, status, attempt=A)]
        yield 'sync-' + status, history(2, None, events, [attempt_row(A, RA, None, status)], [],
                                      active=A), UNKNOWN
    failed = after_b(B_FAILED, 5, 'failed')
    yield 'failed-delivery', deliver(failed), dict(FAILED, disposition='stale')
    for status in ('failed', 'retired'):
        events = B_QUEUE + [event(4, status, attempt=B)]
        yield 'queued-to-' + status, after_b(events, 4, status), dict(FAILED, status=status)

    queued = after_b(B_QUEUE, 3, 'queued', active=B, job=JOB_B)
    for name, original in [('delivery', deliver(queued)), ('form', probe(
            after_c(), 'form', plan=PLAN, state=STATE, generation=GC, event=uid(1008), revision=8))]:
        for label, grant in [('number', 1), ('string', 'true'), ('null', None)]:
            yield name + '-' + label, dict(original, authorized=grant), DENIED
        missing = dict(original)
        del missing['authorized']
        yield name + '-omitted', missing, DENIED
    yield 'foreign-payload', submit(after_c(), dict(RC, plan=OTHER)), DENIED
    yield 'wrong-form-plan', probe(after_c(), 'form', plan=OTHER, state=STATE,
                                   generation=GC, event=uid(1008), revision=8), DENIED
    yield 'failed-form', probe(failed, 'form', plan=PLAN, state=STATE, generation=GA,
                               event=uid(1002), revision=5), dict(FAILED, disposition='reload')
    premature = second_blank()
    premature['draft']['placement'] = True
    yield 'premature-pooled', submit(premature, RD), answer(
        GA, A, 'succeeded', decision=SECOND, closure='invalidated', evidence='design_changed',
        hold=True, next_step='remove_placement', disposition='stale')
    yield 'terminal-wrong-job', deliver(after_c(), attempt=C, job=JOB_B), dict(OK_C, disposition='stale')
    yield 'duplicate-running', deliver(after_b(
        B_QUEUE + [event(4, 'running', attempt=B)], 4, 'running', active=B, job=JOB_B)), answer(
            GA, B, 'running', active=B, hold=True, next_step='busy', disposition='busy')
    yield 'new-key-while-active', submit(queued, request(415, 3, GA)), answer(
        GA, B, 'queued', active=B, hold=True, next_step='busy', disposition='busy')
    for name, path, value in [
        ('malformed-event', ('events', 1), None),
        ('unknown-head-field', ('head', 'unrecognized'), True),
        ('wrong-job-type', ('live_job', 'pk'), True),
        ('reused-queue', ('events', 5, 'job', 'queue'), JOB_B['queue']),
        ('bool-revision', ('events', 0, 'revision'), True),
        ('extra-observation', ('observations',), [OBS_A, OBS_C, OBS_D]),
        ('missing-link', ('events', 7, 'previous'), None),
        ('mutated-acceptance', ('events', 7, 'result', 'used'), 29),
        ('wrong-admitted-base', ('events', 5, 'payload', 'base'), GC),
    ]:
        yield name, changed(queued if name == 'wrong-job-type' else after_c(), path, value), UNKNOWN


def sample_cases():
    # A retained Job record is not an active worker. Its old delivery is stale.
    for events, status in [(B_FAILED, 'failed'), (B_RETIRED, 'retired')]:
        case = after_b(events, 5, status, job=JOB_B)
        yield 'retained-job-' + status, deliver(case), dict(FAILED, status=status, disposition='stale')
    yield 'uncertain-delivery', deliver(after_b(B_UNCERTAIN, 4, 'uncertain', active=B, job=JOB_B)), (
        answer(GA, B, 'uncertain', active=B, hold=True, next_step='reconcile', disposition='unresolved'))

    # Only the first transition out of local via the open decision is modelled.
    initial = request(416, 0, None, design=POOLED_DESIGN)
    yield 'pooled-first', history(
        1, None, [admit(1, B, initial, JOB_B)], [attempt_row(B, initial, JOB_B, 'queued')],
        [], active=B, job=JOB_B, policy='', placement=False), UNKNOWN
    previous = after_d('succeeded')
    repeat = request(417, 8, GD, design=POOLED_DESIGN)
    yield 'pooled-again', history(
        9, RESULT_D, previous['events'] + [admit(9, B, repeat, JOB_B)],
        previous['projections']['attempts'] + [attempt_row(B, repeat, JOB_B, 'queued')], [OBS_A, OBS_D],
        active=B, job=JOB_B, decisions=previous['projections']['decisions'], policy='', placement=False), UNKNOWN

    # Supply matching but out-of-shape R2 samples. A consistency check alone
    # cannot reject these. For a missing cable, shorten all pair lists as well.
    for mode, original in [('local', after_c()), ('pooled', after_d('succeeded'))]:
        for key in ('racks', 'devices', 'used', 'cables'):
            case = deepcopy(original)
            result = case['events'][-1]['result']
            receipt = case['projections']['receipt']
            observation = case['observations'][-1]
            for sample in (result, receipt, observation):
                if key == 'used':
                    sample[key] -= 1
                elif key == 'racks' and mode == 'pooled':
                    sample[key].append(400)
                else:
                    sample[key].pop()
            if key == 'cables':
                for record in (result, receipt, case['events'][-3]['payload'],
                               case['projections']['attempts'][-1]['payload']):
                    record['design']['pairs'].pop()
                observation['pairs'].pop()
            yield mode + '-wrong-' + key, case, UNKNOWN


VECTOR_COUNT = 153


def vectors():
    for group in (lifecycle_cases, request_cases, decision_cases, broken_cases, transition_cases, sample_cases):
        for name, case, expected in group():
            yield name, deepcopy(case), deepcopy(expected)


def encoded(value):
    # Reject bool-vs-int equality and non-JSON responses. Preserve array order.
    return json.dumps(value, sort_keys=True, allow_nan=False)


@contextmanager
def observe_calls():
    """Bounded to these hooks. SimpleTestCase also disallows ORM queries.

    Observe callback registration at the connection so a pre-imported
    transaction.on_commit is covered. No claim about arbitrary I/O.
    """
    with patch.object(rack_transaction, '_cleanup') as cleanup, \
            patch.object(DeviceGenerationJob, 'enqueue') as enqueue, \
            patch.object(connections['default'], 'on_commit') as callback:
        yield cleanup, enqueue, callback


class SequenceFixtures(SimpleTestCase):
    """These checks run without the reader and cannot demonstrate its behavior."""

    def test_r2_pairs_and_replacement_identities(self):
        self.assertEqual(read_input()['cases']['R2'], {'hosts': 7, 'eligible_oob': [1, 2, 3, 4]})
        a, c, d = (value['projections']['receipt'] for value in (after_a(), after_c(), after_d('succeeded')))
        self.assertEqual(a['design'], c['design'])
        self.assertEqual((a['state'], c['state']), (41, 41))
        self.assertEqual([a['generation'], c['generation']], [uid(201), uid(203)])
        self.assertEqual([a['attempt'], c['attempt']], [uid(101), uid(103)])
        for receipt, sample in [(a, OBS_A), (c, OBS_C), (d, OBS_D)]:
            pooled = receipt is d
            self.assertEqual((len(receipt['racks']), len(receipt['devices']), receipt['used'],
                              len(receipt['cables'])), (0, 14, 26, 20) if pooled else (3, 15, 30, 22))
            for key in ('attempt', 'generation', 'devices', 'racks', 'cables'):
                self.assertEqual(receipt[key], sample[key])
            for key in ('devices', 'racks', 'cables'):
                if receipt is not a:
                    self.assertTrue(set(a[key]).isdisjoint(receipt[key]))
            pairs = receipt['design']['pairs']
            self.assertEqual(encoded(pairs), encoded(sample['pairs']))
            self.assertEqual(receipt['used'], sample['used'])
            self.assertEqual(len({port for pair in pairs for port in pair}), 40 if pooled else 44)
            self.assertIn(['h-06/mgmt-p0', 'l-02/E1/2' if pooled else 'l-02/E1/3'], pairs)
            self.assertIn(['h-07/mgmt-p0', 'l-02/E1/3' if pooled else 'l-03/E1/1'], pairs)

    def test_history_and_observation_are_detached(self):
        sample = after_c()
        self.assertEqual([e['revision'] for e in sample['events']], list(range(1, 9)))
        self.assertEqual([e['kind'] for e in sample['events']], [
            'admit', 'success', 'admit', 'uncertain', 'retired', 'admit', 'running', 'success'])
        self.assertEqual([row['status'] for row in sample['projections']['attempts']],
                         ['succeeded', 'retired', 'succeeded'])
        self.assertEqual([row['payload']['request'] for row in sample['projections']['attempts']],
                         [uid(401), uid(402), uid(403)])
        sample['projections']['receipt']['devices'][0] = 999
        self.assertEqual(sample['observations'][1]['devices'][0], 300)
        self.assertEqual(sample['events'][-1]['result']['devices'][0], 300)
        sample['events'][-1]['result']['generation'] = GA
        self.assertEqual(sample['head']['generation'], GC)
        self.assertEqual(after_c()['events'][-1]['result']['generation'], GC)

    def test_observer_detects_direct_hooks_and_imported_callback(self):
        with observe_calls() as (cleanup, enqueue, callback):
            on_commit(lambda: None)
            DeviceGenerationJob.enqueue()
            rack_transaction._cleanup(None)
        for hook in (cleanup, enqueue, callback):
            hook.assert_called_once()

    def test_late_success_and_pair_swap_keep_the_positive_witness(self):
        cases = {name: case for name, case, _ in broken_cases()}
        events = cases['late-success']['events']
        good = after_c()
        self.assertEqual(events[-1]['kind'], 'success')
        self.assertEqual(events[-2]['kind'], 'uncertain')
        self.assertEqual(good['events'][-2]['kind'], 'running')
        events[-2]['kind'] = 'running'
        self.assertEqual(cases['late-success'], good)

        swapped = cases['swapped-observed-pairs']
        recorded = swapped['events'][-1]['result']['design']['pairs']
        self.assertEqual(recorded, good['observations'][1]['pairs'])
        observed = swapped['observations'][1]['pairs']
        self.assertEqual(recorded[5:7], [['h-06/mgmt-p0', 'l-02/E1/3'], ['h-07/mgmt-p0', 'l-03/E1/1']])
        self.assertEqual(observed[5:7], [['h-06/mgmt-p0', 'l-03/E1/1'], ['h-07/mgmt-p0', 'l-02/E1/3']])
        self.assertNotEqual(recorded, observed)
        self.assertCountEqual([p for pair in recorded for p in pair], [p for pair in observed for p in pair])

    def test_mutations_retain_independent_comparators(self):
        base = after_c()
        for name, case, expected in broken_cases():
            with self.subTest(case=name):
                changed_parts = {key for key in ('events', 'head', 'observations', 'projections')
                                 if encoded(case[key]) != encoded(base[key])}
                if name == 'foreign-clone':
                    self.assertEqual(changed_parts, {'events', 'head', 'projections'})
                    self.assertEqual(case['observations'][1]['plan'], PLAN)
                else:
                    self.assertEqual(len(changed_parts), 1)
                self.assertEqual(expected, DENIED if name == 'unauthorized-corruption' else UNKNOWN)

    def test_vector_inventory_and_answer_sensitivity(self):
        cases = list(vectors())
        self.assertEqual(len(cases), len({name for name, _, _ in cases}))
        by_name = {name: answer for name, _, answer in cases}
        self.assertEqual(by_name['first']['success'], uid(201))
        self.assertEqual(by_name['queued']['active'], uid(102))
        self.assertEqual(by_name['same-design-new-generation']['success'], uid(203))
        self.assertEqual(by_name['failed']['next_step'], 'fresh_admission')
        self.assertEqual(by_name['missing-job']['next_step'], 'reconcile')
        self.assertEqual(by_name['revoked'], {'denied': True})
        self.assertEqual({by_name[name]['closure'] for name in ('consumed', 're-opt-in')},
                         {'consumed', 'invalidated'})
        self.assertEqual(by_name['second-blank']['decision'], uid(302))
        self.assertEqual(by_name['choice-survives-failed']['decision'], uid(302))
        self.assertEqual(by_name['choice-survives-retired']['decision'], uid(302))
        self.assertEqual({by_name[name]['disposition'] for name in ('fresh-repeat', 'stale-base', 'conflict-actor')},
                         {'fresh', 'stale', 'conflict'})
        self.assertEqual(len(cases), VECTOR_COUNT)
        fingerprints = {encoded(case) for _, case, _ in cases}
        self.assertEqual(len(fingerprints), len(cases), 'duplicate scenario inputs')
        print(f'#827 sequence fixtures: {len(cases)} distinct vectors', flush=True)

    def test_replay_and_replacement_are_different_operations(self):
        inputs = {name: case for name, case, _ in request_cases()}
        for index, name in enumerate(('replay-a', 'replay-b', 'replay-c')):
            case = inputs[name]
            payload = case['query']['payload']
            self.assertEqual(payload, case['projections']['attempts'][index]['payload'])
            self.assertIsNot(payload, case['projections']['attempts'][index]['payload'])
        replay = inputs['replay-c']['query']['payload']
        for name in ('conflict-base', 'conflict-revision', 'conflict-actor', 'conflict-design',
                     'conflict-head', 'conflict-destination'):
            with self.subTest(case=name):
                conflict = inputs[name]['query']['payload']
                self.assertEqual({k for k in replay if conflict[k] != replay[k]}, {name.removeprefix('conflict-')})
        old = inputs['stale-after-failure']
        self.assertEqual(old['head']['generation'], old['query']['payload']['base'])
        self.assertNotEqual(old['head']['revision'], old['query']['payload']['revision'])
        self.assertEqual(inputs['fresh-repeat']['query']['payload']['design'], replay['design'])
        self.assertNotEqual(inputs['fresh-repeat']['query']['payload']['request'], replay['request'])


class SequenceContract(SimpleTestCase):
    def test_evaluate_each_sequence_without_side_effects(self):
        module = 'netbox_hedgehog.services._rack_sequence'
        try:
            reader = import_module(module)
        except ModuleNotFoundError as exc:
            if exc.name != module:
                raise
            self.fail('Missing private sequence evaluator. Zero sequence comparisons executed.')

        cases = list(vectors())
        self.assertEqual(len(cases), VECTOR_COUNT)
        reached = passed = 0
        for name, case, expected in cases:
            with self.subTest(case=name):
                before = encoded(case)
                with observe_calls() as (cleanup, enqueue, callback):
                    reached += 1
                    observed = reader.evaluate(**case)
                cleanup.assert_not_called()
                enqueue.assert_not_called()
                callback.assert_not_called()
                self.assertEqual(encoded(case), before)
                self.assertEqual(encoded(observed), encoded(expected))
                passed += 1
        print(f'#827 sequence comparisons: {reached} reached, {passed} passed', flush=True)
        self.assertEqual(reached, VECTOR_COUNT)
