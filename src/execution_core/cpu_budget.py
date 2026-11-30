# SPDX-License-Identifier: MIT

"""CPU reservations on the Docker daemon shared by repository workers."""

import json
import re

from .socket_lock import daemon_unreachable, docker_invoke

JOB_CPUS = 2
SERVICE_CPUS = 1

_PREFIX = "rookrunner-cpu-slot-"
_OWNER = "rookrunner.cpu-reservation"
_LIMIT = "rookrunner.cpu-budget"


class BudgetError(Exception):
    """Admission or cleanup could not be confirmed on the selected daemon."""


def job_cpus(jobs):
    """One job container runs the selected closure in sequence."""

    def service_counts(group):
        for job in group:
            if "call" in job:
                yield from service_counts(job["call"]["jobs"])
            else:
                yield len(job.get("services", []))

    return JOB_CPUS + SERVICE_CPUS * max(service_counts(jobs), default=0)


def _docker(*args):
    try:
        code, stdout, stderr = docker_invoke(args, 10)
        if code == 0:
            return stdout.decode().strip()
        if daemon_unreachable(stderr):
            raise BudgetError("Docker is unreachable; the worker cannot execute this run")
    except (OSError, UnicodeError):
        pass
    raise BudgetError("cannot verify the Docker host CPU budget")


def host_budget():
    data = _docker("info", "--format", "{{.ID}} {{.NCPU}} {{json .Labels}}")
    try:
        engine, count, raw_labels = data.split(" ", 2)
        capacity = int(count)
        for label in json.loads(raw_labels) or []:
            key, _, value = label.partition("=")
            if key == _LIMIT:
                capacity = min(capacity, int(value))
        if engine and capacity > 0:
            return engine, capacity
    except (ValueError, TypeError, AttributeError):
        pass
    raise BudgetError("Docker host CPU budget must be a positive integer")


def occupied_slots():
    lines = _docker(
        "volume",
        "ls",
        "--filter",
        f"name=^{_PREFIX}[0-9]+$",
        "--format",
        '{{.Name}} {{.Label "' + _OWNER + '"}}',
    )
    slots = {}
    for line in lines.splitlines():
        name, _, owner = line.partition(" ")
        if re.fullmatch(_PREFIX + r"[0-9]+", name):
            slots[name] = owner
    return slots


def release_cpus(owner):
    owned = [name for name, identity in occupied_slots().items() if identity == owner]
    if owned:
        _docker("volume", "rm", *owned)


def reserve_cpus(owner, cost, capacity, occupied):
    """Volume creation preserves the first creator's labels, even across clients."""
    available = []
    for index in range(capacity):
        name = f"{_PREFIX}{index}"
        if name not in occupied or occupied[name] == owner:
            available.append(name)
        if len(available) == cost:
            break
    if len(available) < cost:
        return False
    for name in available:
        if occupied.get(name) != owner:
            _docker("volume", "create", "--label", f"{_OWNER}={owner}", name)
    occupied.clear()
    occupied.update(occupied_slots())
    if len(occupied) <= capacity and all(occupied.get(name) == owner for name in available):
        return True
    release_cpus(owner)
    return False
