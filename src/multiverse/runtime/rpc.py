"""Bounded core transport for adapter-owned native JSON-RPC control plans.

This connects only to a declared local Unix WebSocket endpoint. It never starts,
resumes, interrupts or stops a native server. Short-lived control plans never
answer native requests; the launch relay can carry adapter-validated answers
over the owning terminal's existing connection.
"""
import asyncio
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from itertools import groupby
import json
import time
from uuid import uuid4

from websockets.asyncio.client import unix_connect
from websockets.exceptions import WebSocketException

from ..harnesses.types import LocalProtocolError, NativeResult
from . import turn_events


MAX_RESPONSE_BYTES = 64 * 1024 * 1024


def _response_limit(spec):
    limit = spec.max_response_bytes
    if type(limit) is not int or not 1 <= limit <= MAX_RESPONSE_BYTES:
        raise ValueError('Native RPC response budget must be between 1 byte and 64 MiB')
    return limit


async def _exchange(connection, plan, request, max_requests, send):
    """Send a plan's requests in turn, feeding it each response, until it returns.

    Returns (True, what the plan returned), or (False, None) when it wants more
    than `max_requests`. Notifications that arrive before a response are skipped:
    approvals belong to the attached native TUI (even an error response could
    resolve a native permission request), and a snapshot response supersedes
    earlier events. `send(message, kind)` writes a request or notification.
    """
    for identifier in range(1, max_requests + 1):
        await send({'jsonrpc': '2.0', 'id': identifier, 'method': request.method, 'params': request.params}, 'request')
        while True:
            value = json.loads(await connection.recv())
            if not isinstance(value, dict):
                raise ValueError('Native RPC returned a non-object')
            if 'method' in value:
                continue
            if value.get('id') != identifier:
                raise ValueError('Native RPC response ID mismatch')
            break
        if 'result' in value and 'error' not in value:
            for notification in request.on_success:
                await send({'jsonrpc': '2.0', 'method': notification.method, 'params': notification.params}, 'notification')
        try:
            request = plan.send(value)
        except StopIteration as done:
            return True, done.value
    return False, None


async def _execute(spec, timeout, record_connection=None):
    plan = spec.plan()
    connection_id = str(uuid4())
    if record_connection:
        record_connection({'id': connection_id, 'role': 'control RPC', 'endpoint': spec.socket_path, 'state': 'opening'})
    try:
        response_limit = _response_limit(spec)
        async with asyncio.timeout(timeout):
            async with unix_connect(spec.socket_path, compression=None, open_timeout=timeout,
                                    close_timeout=0.2, ping_interval=None, max_size=response_limit,
                                    max_queue=2 if response_limit > 1024 * 1024 else 8) as connection:
                async def send(value, _kind):
                    payload = json.dumps(value, ensure_ascii=False)
                    if len(payload.encode()) > 1024 * 1024:
                        raise ValueError('Native RPC request exceeds 1 MiB')
                    await connection.send(payload)

                request = next(plan)
                if not 1 <= spec.max_requests <= 256:
                    raise ValueError('Native RPC request budget must be between 1 and 256')
                finished, result = await _exchange(connection, plan, request, spec.max_requests, send)
                if not finished:
                    raise ValueError(f'Native RPC plan exceeds {spec.max_requests} requests')
                if not isinstance(result, NativeResult):
                    raise ValueError('Native RPC plan did not return a NativeResult')
                return result
    except WebSocketException as error:
        raise RuntimeError(f'Native RPC transport failed: {error}; acceptance may be unknown') from error
    except TimeoutError as error:
        raise TimeoutError('Native RPC timed out; acceptance may be unknown') from error
    finally:
        plan.close()
        if record_connection:
            record_connection({'id': connection_id, 'role': 'control RPC', 'endpoint': spec.socket_path, 'state': 'closed'})


def execute(spec, timeout=10, record_connection=None):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        # Shared synchronous tools may be called by a TUI event handler.
        # Keep the bounded protocol on its own loop in that case.
        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(asyncio.run, _execute(spec, timeout, record_connection)).result()
    return asyncio.run(_execute(spec, timeout, record_connection))


async def watch(spec, interpret, publish, timeout=5, *, record_connection=None):
    """Run an adapter's bounded snapshot plan, then consume passive notifications.

    The caller cancels this task at launch end. Connection loss or protocol errors
    invalidate the observation; no reconnect, server startup or request replies.
    """
    plan = spec.plan()
    connection_id = str(uuid4())
    if record_connection:
        record_connection({'id': connection_id, 'role': 'status stream', 'endpoint': spec.socket_path, 'state': 'opening'})
    try:
        response_limit = _response_limit(spec)
        async with unix_connect(spec.socket_path, compression=None, open_timeout=timeout,
                                close_timeout=0.2, ping_interval=20, ping_timeout=20,
                                max_size=response_limit,
                                max_queue=2 if response_limit > 1024 * 1024 else 8) as connection:
            async with asyncio.timeout(timeout):
                async def send(value, kind):
                    payload = json.dumps(value)
                    if len(payload.encode()) > 1024 * 1024:
                        raise ValueError(f'Native RPC {kind} exceeds 1 MiB')
                    await connection.send(payload)

                if not 1 <= spec.max_requests <= 256:
                    raise ValueError('Native RPC request budget must be between 1 and 256')
                finished, initial = await _exchange(connection, plan, next(plan), spec.max_requests, send)
                if not finished:
                    raise ValueError('Native RPC snapshot exceeded request budget')
                if not isinstance(initial, NativeResult) or initial.state != 'ok':
                    return
                publish(initial.value)
            async for payload in connection:
                value = json.loads(payload)
                if not isinstance(value, dict):
                    raise ValueError('Native RPC returned a non-object')
                observed = interpret(value)
                if observed is not None:
                    publish(observed)
    except (OSError, WebSocketException, TimeoutError, ValueError):
        pass  # Status is optional; native terminal execution remains authoritative.
    finally:
        plan.close()
        if record_connection:
            record_connection({'id': connection_id, 'role': 'status stream', 'endpoint': spec.socket_path, 'state': 'closed'})
        publish('unknown')


class LaunchProxy:
    """A runner-owned local relay into a shared service, with adapter transforms."""
    # Interactive replies can contain an entire resumed conversation, including
    # tool output and images. The small control-RPC budget is inappropriate here.
    MAX_MESSAGE_SIZE = 64 * 1024 * 1024
    MAX_QUEUE = 2
    POST_BIND_TIMEOUT = 3
    RELAY_CLOSE_TIMEOUT = 1
    MAX_DELIVERY_OBSERVATIONS = 128
    MAX_EVENT_BATCHES = turn_events.MAX_RELAY_BATCHES

    def __init__(self, spec, protocol, bind, record_error=lambda error: None,
                 publish_usage=lambda usage: None, record_lost=lambda reason: None,
                 record_refusal=lambda evidence: None, record_connection=None, record_primary_event=lambda event: None,
                 navigation=None, relay_context=None, record_delivery_observation=None, record_delivery_error=None,
                 record_prompt_transitions=None, publish_prompt_events=None, record_turn_transitions=None,
                 record_post_bind=None):
        import threading
        self.spec, self.protocol, self.bind = spec, protocol, bind
        self.record_error = record_error
        self.publish_usage = publish_usage
        self.record_lost = record_lost
        self.record_refusal = record_refusal
        self.record_connection = record_connection
        self.record_primary_event = record_primary_event
        self.navigation = navigation
        self.relay_context = dict(relay_context or {})
        self.record_delivery_observation = record_delivery_observation
        self.record_delivery_error = record_delivery_error
        self.record_prompt_transitions = record_prompt_transitions
        self.record_turn_transitions = record_turn_transitions
        self.record_post_bind = record_post_bind
        self.publish_prompt_events = publish_prompt_events
        self.prompt_batches = deque()
        self.turn_batches = deque()
        self.reserved_batches = set()
        self.native_fences = deque()
        self.native_fence_lock = threading.Lock()
        self.event_ready = None
        self.event_loop = None
        self.prompt_stage_lock = threading.Lock()
        self.turn_stage_lock = threading.Lock()
        self.event_generation = 0
        self.event_drains = {}
        self.delivery_observations = OrderedDict()
        self.delivery_overflow_reported = False
        self.delivery_error_pending = None
        self.delivery_observation_error = None
        self.owner = None
        self.lost = None
        self.stopped, self.ready = threading.Event(), threading.Event()
        self.error = None
        self.thread = threading.Thread(target=self._run, name='native-launch-proxy', daemon=True)

    def start(self):
        self.thread.start()
        if not self.ready.wait(5):
            self.close()
            raise RuntimeError('Native launch relay did not start')
        if self.error:
            raise RuntimeError(f'Native launch relay failed: {self.error}')

    def close(self):
        self.stopped.set()
        self.thread.join(5)
        if self.thread.is_alive():
            raise TimeoutError('Native launch relay is still closing')

    async def _after_bind(self, protocol):
        after_bind = getattr(protocol, 'after_bind', None)
        if after_bind is None and self.record_post_bind is None:
            return
        settled, notice = False, None
        try:
            spec = after_bind(self.spec['upstream_path']) if after_bind is not None else None
            observed = (await _execute(spec, self.POST_BIND_TIMEOUT, self.record_connection)
                        if spec is not None else None)
            # A timeout or unknown result can leave a native write in flight.
            settled = observed is None or observed.state in ('ok', 'unavailable', 'error')
            if observed is not None and observed.state != 'ok':
                raise ValueError(observed.reason)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
            notice = f'Native session naming failed: {error}'
        if self.record_post_bind is not None:
            try:
                self.record_post_bind(settled, notice)
                return
            except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
                if notice is None:
                    notice = f'Native session naming result could not be recorded: {error}'
        if notice is not None:
            self._record_error(notice)

    def _record_error(self, error):
        try:
            self.record_error(error)
        except (OSError, ValueError):
            pass  # Outdated launches cannot write diagnostics into a new runtime.

    def _lost(self, reason):
        if self.stopped.is_set() or self.lost is not None:
            return
        self.lost = reason
        try:
            self.stage_adapter_events()
            self.record_lost(reason)
        except (OSError, ValueError):
            pass

    def _run(self):
        try:
            asyncio.run(self._serve())
        except Exception as error:
            self.error = error
            self._lost(str(error))
        finally:
            self.ready.set()

    async def _serve(self):
        from websockets.asyncio.server import unix_serve
        worker = (asyncio.create_task(self._publish_deliveries())
                  if self.record_delivery_observation is not None else None)
        events = None
        if self.record_prompt_transitions is not None or self.record_turn_transitions is not None:
            self.event_ready = asyncio.Event()
            self.event_loop = asyncio.get_running_loop()
            events = asyncio.create_task(self._publish_adapter_events())
        try:
            async with unix_serve(self._connection, self.spec['socket_path'], compression=None,
                                  close_timeout=.2, max_size=self.MAX_MESSAGE_SIZE, max_queue=self.MAX_QUEUE):
                self.ready.set()
                while not self.stopped.is_set():
                    await asyncio.sleep(.1)
        finally:
            if self.event_ready is not None:
                self.event_ready.set()
            workers = [task for task in (worker, events) if task is not None]
            if workers:
                try:
                    await asyncio.wait_for(asyncio.gather(*workers), self.RELAY_CLOSE_TIMEOUT)
                except asyncio.TimeoutError:
                    pass  # Unpublished positives keep the existing bounded lookup fallback.

    async def _publish_adapter_events(self):
        while not self.stopped.is_set() or self._event_batch_count() or self.event_drains or self.native_fences:
            if self.event_drains and self._event_batch_count() < self.MAX_EVENT_BATCHES:
                self._retry_event_drains()
            if not self._event_batch_count() and not self.native_fences:
                if self.stopped.is_set():
                    break
                await self.event_ready.wait()
                self.event_ready.clear()
                continue
            staged = await asyncio.to_thread(self.stage_adapter_events)
            if self.publish_prompt_events is not None:
                await asyncio.to_thread(self.publish_prompt_events)
            if staged is False:
                await asyncio.sleep(.02)

    def stage_adapter_events(self, *, fenced=False, admitted=None):
        """Off-loop fence for metadata already admitted before a status update or switch."""
        if admitted is None and not self._resume_fences():
            return False
        with self.turn_stage_lock:
            prompts, turns = admitted if admitted is not None else (None, None)
            if self.stage_prompt_events(fenced=fenced, admitted=prompts) is False:
                return False
            # Leave work in the queue until it is accepted. The event loop
            # still counts this prefix against its admission limit.
            self._retire_reserved(self.turn_batches)
            queued = self._queued_prefix(self.turn_batches, turns)
            for (record, native_id, generation), group in groupby(queued, key=lambda batch: batch[:3]):
                batches = list(group)
                try:
                    edges = tuple(edge for _, _, _, batch in batches
                                  if 0 < len(batch) <= turn_events.MAX_BATCH and all(map(turn_events.valid, batch))
                                  for edge in batch)
                    if edges and not self._record_event_batch(record, native_id, generation, edges,
                                                              fenced=fenced, turns=True):
                        return False
                except Exception:
                    pass  # Optional metadata never takes over transport health.
                for _ in batches:
                    self.turn_batches.popleft()

    @staticmethod
    def _record_event_batch(record, native_id, generation, edges, *, fenced, turns=False):
        if record(native_id, generation, edges) is not False:
            return True
        if not fenced:
            return False
        from ..universe import agents

        return agents.retain_fenced_batch(native_id, generation, edges, turns=turns)

    def stage_prompt_events(self, *, fenced=False, admitted=None):
        with self.prompt_stage_lock:
            self._retire_reserved(self.prompt_batches)
            for record, native_id, generation, transitions in self._queued_prefix(self.prompt_batches, admitted):
                try:
                    if not self._record_event_batch(record, native_id, generation, transitions, fenced=fenced):
                        return False
                except Exception:
                    pass  # Optional metadata never takes over transport health.
                self.prompt_batches.popleft()

    def _retire_reserved(self, queue):
        while queue and id(queue[0]) in self.reserved_batches:
            self.reserved_batches.remove(id(queue.popleft()))

    def _queued_prefix(self, queue, admitted):
        queued = tuple(queue)
        if admitted is None:
            return queued
        selected = set(map(id, admitted))
        return tuple(batch for batch in queued if id(batch) in selected)

    def _reserve_remaining(self, admitted, reserve=None):
        from ..universe import agents

        with self.turn_stage_lock, self.prompt_stage_lock:
            self._retire_reserved(self.prompt_batches)
            self._retire_reserved(self.turn_batches)
            prompts = self._queued_prefix(self.prompt_batches, admitted[0])
            turns = self._queued_prefix(self.turn_batches, admitted[1])
            if not (reserve or agents.reserve_fenced_batches)(prompts, turns):
                return False
            self.reserved_batches.update(map(id, (*prompts, *turns)))

    def _capture_fence(self, *, include_turns):
        from ..universe import agents

        protected = {id(batch) for fence in self.native_fences for group in fence.admitted for batch in group}
        prompts = tuple(batch for batch in tuple(self.prompt_batches) if id(batch) not in protected)
        turns = tuple(batch for batch in tuple(self.turn_batches) if id(batch) not in protected) if include_turns else ()
        return agents.capture_fenced_batches(self, (prompts, turns), self._reserve_remaining)

    def stage_status_events(self, status):
        """Working and waiting can precede turn input proof. A known prompt close still goes first."""
        include_turns = status not in ('working', 'waiting')
        earlier_ready = self._resume_fences()
        admitted = self._capture_fence(include_turns=include_turns)
        if not earlier_ready:
            return self._reserve_remaining(admitted)
        if include_turns:
            staged = self.stage_adapter_events(fenced=True, admitted=admitted)
        else:
            staged = self.stage_prompt_events(fenced=True, admitted=admitted[0])
        if staged is False:
            return self._reserve_remaining(admitted)

    def defer_native_fence(self, fence):
        self.native_fences.append(fence)
        if self.event_loop is not None:
            try:
                self.event_loop.call_soon_threadsafe(self.event_ready.set)
            except RuntimeError:
                pass  # The runner can retry from its final boundary.

    def _resume_fences(self):
        from ..universe import agents

        if not self.native_fences:
            return True
        if not self.native_fence_lock.acquire(blocking=False):
            return False
        try:
            while self.native_fences:
                if not agents.resume_native_fence(self.native_fences[0]):
                    return False
                self.native_fences.popleft()
            return True
        finally:
            self.native_fence_lock.release()

    def stage_boundary_events(self):
        if not self._resume_fences():
            return False
        admitted = self._capture_fence(include_turns=True)
        if self.stage_adapter_events(admitted=admitted) is False:
            return self._reserve_remaining(admitted)

    def _event_batch_count(self):
        return len(self.prompt_batches) + len(self.turn_batches)

    def _admit_event_transitions(self, record, drain, generation):
        if generation != self.event_generation:
            return
        batches = self.turn_batches if record is self.record_turn_transitions else self.prompt_batches
        try:
            while self._event_batch_count() < self.MAX_EVENT_BATCHES:
                batch = drain()
                if batch is None:
                    return
                native_id, transitions = batch
                batches.append((record, native_id, generation, transitions))
                self.event_ready.set()
            self.event_drains[record] = drain, generation
        except Exception:
            pass  # The ordinary prompt and transcript reads are still available.

    def _retry_event_drains(self):
        for record in tuple(self.event_drains):
            drain, generation = self.event_drains.pop(record)
            self._admit_event_transitions(record, drain, generation)

    def _observe_delivery(self, protocol, value):
        if self.record_delivery_observation is None:
            return
        observe = getattr(protocol, 'delivery_observation', None)
        if observe is None:
            return
        from .delivery_observations import metadata
        try:
            event = metadata(observe(value))
            if event is None:
                return
            key = tuple(event[field] for field in ('native_session_id', 'client_message_id', 'turn_id', 'item_id'))
            if key not in self.delivery_observations and len(self.delivery_observations) >= self.MAX_DELIVERY_OBSERVATIONS:
                if not self.delivery_overflow_reported:
                    self.delivery_overflow_reported = True
                    self._delivery_error('capacity')
                return
            self.delivery_observations[key] = event
        except Exception:
            self._delivery_error('unavailable')

    def _delivery_error(self, code):
        from .delivery_observations import DIAGNOSTICS
        self.delivery_observation_error = DIAGNOSTICS[code]
        self.delivery_error_pending = code  # One fixed code, never I/O on incoming forwarding.

    async def _publish_deliveries(self):
        while not self.stopped.is_set() or self.delivery_observations or self.delivery_error_pending:
            code = self.delivery_error_pending
            if code is not None:
                try:
                    recorded = (await asyncio.to_thread(self.record_delivery_error, code)
                                if self.record_delivery_error is not None else True)
                except Exception:
                    recorded = True  # Even a diagnostic must not disable this optional observer.
                if recorded is not False and self.delivery_error_pending == code:
                    self.delivery_error_pending = None
            if not self.delivery_observations:
                if self.stopped.is_set():
                    break
                await asyncio.sleep(.05)
                continue
            key, event = next(iter(self.delivery_observations.items()))
            try:
                published = await asyncio.to_thread(self.record_delivery_observation, event)
            except Exception:
                self._delivery_error('save_failed')
                published = True
            if published is not False:
                self.delivery_observations.pop(key, None)
            elif self.stopped.is_set():
                break
            else:
                await asyncio.sleep(.05)

    async def _connection(self, client):
        if self.lost is not None:
            await client.close(code=1011, reason='Native relay lost; end this launch and resume the agent')
            return
        ended = None
        failure = None
        connection_id = str(uuid4())
        protocol = self.protocol
        relay_enabled, relay_closed = False, False

        def notify_transitions(hook, record):
            if self.owner is not client or record is None:
                return
            drain = getattr(protocol, hook, None)
            if drain is not None:
                self._admit_event_transitions(record, lambda: drain() if self.owner is client else None,
                                              self.event_generation)

        async def close_optional():
            nonlocal relay_closed
            if not relay_enabled or relay_closed:
                return
            relay_closed = True
            close_relay = getattr(protocol, 'relay_close', None)
            if close_relay is not None:
                try:
                    async with asyncio.timeout(self.RELAY_CLOSE_TIMEOUT):
                        await close_relay()
                except Exception:
                    self._record_error('Native prompt cleanup is unavailable; its answers remain unconfirmed')
        if self.record_connection:
            self.record_connection({'id': connection_id, 'role': 'terminal relay',
                                    'endpoint': self.spec['upstream_path'], 'state': 'opening'})
        try:
            for_connection = getattr(self.protocol, 'for_connection', None)
            if for_connection is not None:
                protocol = for_connection(connection_id, lambda: self.owner is client)
            prepare_relay = getattr(protocol, 'relay_context', None)
            if prepare_relay is not None:
                try:
                    context = dict(self.relay_context)
                    if self.record_prompt_transitions is not None:
                        context['notify_prompt_transitions'] = lambda: notify_transitions(
                            'relay_prompt_transitions', self.record_prompt_transitions)
                    if self.record_turn_transitions is not None:
                        context['notify_turn_transitions'] = lambda: notify_transitions(
                            'relay_turn_transitions', self.record_turn_transitions)
                    prepare_relay(context)
                    relay_enabled = True
                except Exception:
                    self._record_error('Native prompt context is unavailable; answer in the terminal')
            async with unix_connect(self.spec['upstream_path'], compression=None, open_timeout=5,
                                    close_timeout=.2, max_size=self.MAX_MESSAGE_SIZE,
                                    max_queue=self.MAX_QUEUE) as upstream:
                send_gate = asyncio.Lock()

                async def generated(candidate):
                    # The adapter claims/revalidates under the same gate as the
                    # terminal's transform and send, after its off-loop pickup.
                    async with send_gate:
                        value = protocol.relay_claim(candidate)
                        if value is None:
                            return
                        try:
                            if (not isinstance(value, dict) or set(value) - {'jsonrpc', 'id', 'result'}
                                    or 'result' not in value or type(value.get('id')) not in (str, int)
                                    or value.get('jsonrpc', '2.0') != '2.0'):
                                raise ValueError('Native prompt pickup must produce a JSON-RPC result response')
                            payload = json.dumps(value, ensure_ascii=False, allow_nan=False)
                            if len(payload.encode()) > self.MAX_MESSAGE_SIZE:
                                raise ValueError('Native relay generated message exceeds size limit')
                            await upstream.send(payload)
                        except BaseException:
                            protocol.relay_sent(candidate, False)
                            raise
                        protocol.relay_sent(candidate, True)

                async def local_error(error, value, outgoing):
                    # Correlation is adapter-owned, but the transport never
                    # reflects a different ID, answers a notification, or sends
                    # a native request's answer to the terminal instead.
                    identifier = value.get('id')
                    if (error.request_id is None or isinstance(identifier, bool)
                            or not isinstance(identifier, (str, int))
                            or type(identifier) is not type(error.request_id)
                            or identifier != error.request_id):
                        return
                    is_request = isinstance(value.get('method'), str) and bool(value['method'])
                    destination = 'client' if outgoing or not is_request else 'upstream'
                    if (outgoing and not is_request) or error.destination != destination:
                        return
                    reply = json.dumps({'jsonrpc': '2.0', 'id': identifier, 'error': {
                        'code': error.code, 'message': str(error)}}, ensure_ascii=False)
                    if len(reply.encode()) > self.MAX_MESSAGE_SIZE:
                        return
                    await (client if destination == 'client' else upstream).send(reply)

                async def navigate(direction, value):
                    describe = getattr(protocol, 'navigation', None)
                    event = describe(direction, value) if describe else None
                    if event is None:
                        return None
                    try:
                        if (not isinstance(event, dict) or event.get('action') not in ('begin', 'commit', 'abort')
                                or self.navigation is None):
                            raise ValueError('This launch does not support conversation switching; resume with a current bridge')
                        if event['action'] == 'commit':
                            while self.event_drains:
                                if await asyncio.to_thread(self.stage_adapter_events) is False:
                                    await asyncio.sleep(.02)
                                self._retry_event_drains()
                        # Sends hold launch.lock while awaiting their own RPC.
                        # Never block this event loop acquiring that same lock.
                        answer = await asyncio.to_thread(self.navigation, event['action'], event)
                        if event['action'] == 'commit' and isinstance(answer, dict):
                            generation = answer.get('generation')
                            if type(generation) is int and generation >= 0:
                                self.event_generation = generation
                        protocol.navigation_done(event, answer)
                        return event if event['action'] in ('commit', 'abort') else None
                    except (OSError, ValueError, RuntimeError) as error:
                        failed = getattr(protocol, 'navigation_failed', None)
                        if failed is not None:
                            failed(event, str(error))
                        raise LocalProtocolError(str(error), request_id=value.get('id')) from error

                async def transfer(payload, target, outgoing):
                    try:
                        value = json.loads(payload)
                    except (ValueError, UnicodeError):
                        if isinstance(payload, bytes):
                            await target.send(payload)
                            return
                        raise ValueError('Native relay received malformed JSON')
                    if not isinstance(value, dict):
                        raise ValueError('Native relay received a non-object')
                    original = value
                    resolved_navigation = None
                    if outgoing:
                        try:
                            value = protocol.outgoing(value)
                            if value is None:
                                return
                            before_send = getattr(protocol, 'relay_before_send', None)
                            if before_send is not None:
                                try:
                                    await before_send(value)
                                except OSError as error:
                                    raise LocalProtocolError(
                                        'Native prompt state could not be saved; input was not forwarded',
                                        request_id=value.get('id')) from error
                            resolved_navigation = await navigate('outgoing', value)
                        except LocalProtocolError as error:
                            await local_error(error, value, True)
                            return
                        except (ValueError, TypeError, KeyError) as error:
                            self._record_error(str(error))
                            await client.send(json.dumps({'id': value.get('id'), 'error': {
                                'code': -32602, 'message': f'Native launch preparation failed: {error}'}}))
                            return
                        observe_event = getattr(protocol, 'primary_event', None)
                        if observe_event is not None:
                            event = observe_event('outgoing', value)
                            if event is not None:
                                self.record_primary_event(event)
                    else:
                        try:
                            native_id = protocol.incoming(value)
                            resolved_navigation = await navigate('incoming', value)
                        except LocalProtocolError as error:
                            await local_error(error, value, False)
                            return
                        except (ValueError, TypeError, KeyError) as error:
                            if not getattr(protocol, 'bound', False):
                                self.record_refusal({'source': 'adapter-validation', 'method': 'binding',
                                                     'code': None, 'message': str(error), 'native_id': None})
                            raise
                        observe_event = getattr(protocol, 'primary_event', None)
                        if observe_event is not None:
                            event = observe_event('incoming', value)
                            if event is not None:
                                self.record_primary_event(event)
                        refusal = getattr(protocol, 'launch_refusal', None)
                        if refusal is not None:
                            self.record_refusal(refusal)
                        if native_id is not None:
                            self.bind(native_id)
                            self.owner = client
                            await self._after_bind(protocol)
                        observe = getattr(protocol, 'usage', None)
                        if observe is not None:
                            try:
                                usage = observe(value)
                                if usage is not None:
                                    self.publish_usage(usage)
                            except (OSError, ValueError, TypeError, KeyError):
                                pass  # Optional telemetry must not disrupt the TUI.
                        self._observe_delivery(protocol, value)
                    notify_transitions('relay_prompt_transitions', self.record_prompt_transitions)
                    notify_transitions('relay_turn_transitions', self.record_turn_transitions)
                    if value is not original:
                        encoded = json.dumps(value, ensure_ascii=False)
                        if len(encoded.encode()) > self.MAX_MESSAGE_SIZE:
                            raise ValueError('Native relay message exceeds size limit')
                        payload = encoded.encode() if isinstance(payload, bytes) else encoded
                    await target.send(payload)
                    if resolved_navigation is not None:
                        try:
                            await asyncio.to_thread(self.navigation, 'flush', resolved_navigation)
                        except (OSError, ValueError, RuntimeError) as error:
                            self._record_error(f'Saved input after conversation switch: {error}')
                async def forward(source, target, outgoing):
                    nonlocal ended
                    try:
                        async for payload in source:
                            if outgoing:
                                async with send_gate:
                                    await transfer(payload, target, True)
                            else:
                                await transfer(payload, target, False)
                    finally:
                        code = source.close_code
                        if ended is None:
                            ended = ('terminal' if outgoing else 'daemon', code, source.close_reason)
                        if code is not None:
                            await target.close(code=code if code != 1006 else 1011,
                                               reason=source.close_reason or '')
                tasks = [asyncio.create_task(forward(client, upstream, True)),
                         asyncio.create_task(forward(upstream, client, False))]
                pickup = getattr(protocol, 'relay_run', None) if relay_enabled else None
                async def run_pickup():
                    try:
                        await pickup(generated)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        # An adapter must not put an answer or credential in a
                        # diagnostic, or lose the TUI for optional prompt I/O.
                        self._record_error('Native prompt pickup is unavailable; answer in the terminal')
                        await close_optional()
                pickup_task = asyncio.create_task(run_pickup()) if pickup is not None else None
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    if pickup_task is not None:
                        pickup_task.cancel()
                    await asyncio.gather(*tasks, *([pickup_task] if pickup_task else []), return_exceptions=True)
                    await close_optional()
        except (OSError, ValueError, TypeError, WebSocketException) as error:
            failure = str(error)
            self._record_error(str(error))
            # A relay never fabricates answers to native approval requests.
            await client.close(code=1011, reason='Native launch relay failed; see runtime.json')
        finally:
            # A connection view owns only in-memory correlation state. Its
            # cleanup cannot mask a transport failure or fail the primary.
            if protocol is not self.protocol:
                closed = getattr(protocol, 'closed', None)
                if closed is not None:
                    try:
                        closed()
                    except Exception:
                        pass
            if self.record_connection:
                self.record_connection({'id': connection_id, 'role': 'terminal relay',
                                        'endpoint': self.spec['upstream_path'], 'state': 'closed'})
            # Only the bound TUI connection owns launch health. A secondary
            # client's failure must not strand a healthy primary connection.
            normal_exit = ended and ended[0] == 'terminal' and ended[1] in (1000, 1001)
            if (self.owner is client or self.owner is None) and not normal_exit:
                if failure or ended:
                    reason = (f'{ended[0]} connection closed (code {ended[1]}): '
                              f'{failure or ended[2] or "no reason supplied"}' if ended else failure)
                    await asyncio.to_thread(self._lost, reason)
