"""Use the census verdict when reporting native control observations."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
from pathlib import Path
import unittest


_CONTROL_RUN = ContextVar("bus_scale_control_run", default=None)


class DeferredControlObservation(Exception):
    """A collected positive observation outside the selected verdict."""


@contextmanager
def control_observations(verdict):
    run = {"rulings": {row["case"]: row for row in verdict["deferred"]},
           "observations": [], "test": None}
    token = _CONTROL_RUN.set(run)
    try:
        yield run["observations"]
    finally:
        _CONTROL_RUN.reset(token)


def control_is_deferred(case):
    run = _CONTROL_RUN.get()
    return run is not None and case in run["rulings"]


def _collected_measurements(place, home):
    """Retain the metrics that exist even when the second mode cannot run."""
    modes, metrics = {}, {}
    for mode in ("cpu", "diagnostic"):
        bank = place / mode
        receipt = bank / "collection.json"
        if not receipt.is_file():
            receipt = place / (mode + "-collection.json")
        if not receipt.is_file():
            continue
        collection = json.loads(receipt.read_bytes())
        modes[mode] = {**collection["collection"], "cpu_seconds": collection["cpu_seconds"],
                       "stdout_sha256": collection["stdout_sha256"], "stderr_sha256": collection["stderr_sha256"]}
        if not modes[mode]["child_collected"]:
            continue
        if mode == "cpu":
            metrics["cpu_seconds"] = collection["cpu_seconds"]
            continue
        detail = bank / "detail.json"
        if not detail.is_file():
            detail = home.parent / "expanded-diagnostic-detail.json"
        if detail.is_file():
            measured = json.loads(detail.read_bytes())
            if measured["coverage"]["bytes"]:
                metrics["bytes_read"] = sum(measured["read_bytes_by_path"].values())
            if measured["coverage"]["locks"]:
                metrics["max_ledger_lock_seconds"] = measured["hold_families"]["ledger"]["maximum_seconds"]
    return modes, metrics


def observe_control(adapter, owner, case, pair, scale, workspace, place, entry):
    """Run the original positive arm and record a separately ruled outcome."""
    if not control_is_deferred(case):
        return adapter.expanded_observation(owner, case, pair, scale, workspace, place, entry)

    run = _CONTROL_RUN.get()
    ruling = run["rulings"][case]

    def report(modes, metrics, **outcome):
        run["observations"].append({**ruling, "test": run["test"], "scale": scale,
                                    "modes": modes, "metrics": metrics, **outcome})
        print(f"DEFERRED {ruling['row']} ({case}, {scale}x, owner ruling {ruling['owner_ruling_date']})",
              flush=True)

    try:
        arm = adapter.expanded_observation(owner, case, pair, scale, workspace, place, entry)
    except (adapter.UnresolvedObservation, ValueError) as error:
        modes, metrics = _collected_measurements(place, Path(pair["prepared_home"]))
        if (getattr(error, "uncollected_child", False) or not modes
                or not all(mode["child_collected"] for mode in modes.values())):
            raise  # The deferral cannot account for an unobserved or unowned child.
        report(modes, metrics, error={"code": getattr(error, "code", type(error).__name__), "detail": str(error)})
        raise DeferredControlObservation(str(error)) from error
    modes, _metrics = _collected_measurements(place, Path(pair["prepared_home"]))
    report(modes, arm["metrics"], native=arm["native"])
    return arm


class ControlResult(unittest.TextTestResult):
    def startTest(self, test):
        run = _CONTROL_RUN.get()
        run["test"] = test.id()
        self._before_observations = len(run["observations"])
        super().startTest(test)

    def _deferred_status(self):
        if self.showAll:
            self.stream.writeln("DEFERRED")
        elif self.dots:
            self.stream.write("D")
            self.stream.flush()

    def addSuccess(self, test):
        if len(_CONTROL_RUN.get()["observations"]) > self._before_observations:
            self._deferred_status()
        else:
            super().addSuccess(test)

    def addError(self, test, err):
        if isinstance(err[1], DeferredControlObservation):
            self._deferred_status()
        else:
            super().addError(test, err)

    def addSubTest(self, test, subtest, err):
        if err is not None and isinstance(err[1], DeferredControlObservation):
            self._deferred_status()
        else:
            super().addSubTest(test, subtest, err)
