import logging
import secrets
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


log = logging.getLogger(__name__)
current = ContextVar("mediabot_request", default=None)


@dataclass
class RequestTrace:
    id: str
    route: str = "pending"
    outcome: str = "ok"
    routing_started: float | None = None


@dataclass
class Measurement:
    outcome: str = "ok"


def milliseconds(started):
    return round((time.monotonic() - started) * 1000)


@contextmanager
def trace_request(source):
    request = RequestTrace(secrets.token_hex(6))
    token = current.set(request)
    started = time.monotonic()
    try:
        yield
    except BaseException as exc:
        request.outcome = type(exc).__name__
        raise
    finally:
        log.info("request_finished id=%s source=%s route=%s outcome=%s elapsed_ms=%d",
                 request.id, source, request.route, request.outcome, milliseconds(started))
        current.reset(token)


def begin_routing():
    if request := current.get():
        request.routing_started = time.monotonic()


def route(name, *, default=False):
    if request := current.get():
        if default and request.route != "pending":
            return
        request.route = name
        if request.routing_started is not None:
            log.info("request_stage id=%s stage=routing route=%s elapsed_ms=%d",
                     request.id, name, milliseconds(request.routing_started))
            request.routing_started = None


def failure(outcome):
    if request := current.get():
        request.outcome = outcome


@contextmanager
def stage(name, service=None):
    if (request := current.get()) is None:
        yield
        return
    started = time.monotonic()
    measured = Measurement()
    try:
        yield measured
    except BaseException as exc:
        measured.outcome = type(exc).__name__
        raise
    finally:
        log.info("request_stage id=%s stage=%s service=%s outcome=%s elapsed_ms=%d",
                 request.id, name, service or "-", measured.outcome, milliseconds(started))
