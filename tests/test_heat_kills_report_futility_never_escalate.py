"""0.4.36 (Kiroshi plan kill-loop-alarm, 2026-11-15): heat kills COUNT futility and report it; they
never escalate to the owner. The event carries `futile_kills` and every card's `power_w`.

Run: .venv\\Scripts\\python.exe -m pytest -q tests/test_heat_kills_report_futility_never_escalate.py

The incident: Chronos gpu.1's memory junction (90 C dose rule) killed 15 `multiprocessing.spawn`
children of ONE Kiroshi worker in 4.5 h. The owner escalation built for memory (2026-08-30) fired
on heat: 4x "escalating to OWNER ... killing its tree" -- and the worker stayed alive every time,
because it matches never_kill_cmdline_patterns, `targets` came back empty and the ERROR line had
already claimed the kill. One process's death already relieves heat; what to do about a repeat
is the mesh's call (Kiroshi's KILL LOOP alarm, keyed on what the killed slot kept). So:

  G1  three HEAT kills of a role-protected owner's children leave the owner alive, write no stop
      request, and each report carries futile_kills 1, 2, 3 (memory still asks at 2 and kills at
      3: TestOwnerEscalation stays green)
  G2  an owner escalation whose every target is filtered logs no "killing its tree"
  G3  the webhook event carries futile_kills and EVERY card's power_w by NVML index -- never only
      "the matching" card (AT-Field cannot map the junction sensor to an NVML index)

# MUTATION M1: remove the heat exemption                  -> G1 red (owner dies / stop written)
# MUTATION M2: log "killing its tree" before filtering    -> G2 red
# MUTATION M3: drop futile_kills from the event           -> G3 red
# MUTATION M4: send only gpu.1's power                    -> G3 red
"""
from __future__ import annotations

import logging
from dataclasses import replace
from types import SimpleNamespace

from atfield import reporter
from atfield.policy import Action

from tests import test_actuator as _ta   # a module: importing the class would re-collect its tests here


def _heat() -> Action:
    return Action(kind="kill", rule_name="cpu-pkg-hot", base_rule_name="cpu-pkg-hot",
                  signal="system.cpu_package_temp_c", threshold=90.0, fraction_over=1.0,
                  samples_considered=10, latest_value=93.0, triggered_at_ns=0, cooldown_seconds=0)


def _ram() -> Action:
    return replace(_heat(), rule_name="ram-pressure", base_rule_name="ram-pressure",
                   signal="system.ram_used_percent", threshold=90.0, latest_value=95.0)


def test_G1_heat_kills_count_and_report_but_never_reach_the_owner(tmp_path):
    setup = _ta.TestOwnerEscalation()
    actuator, provider, clients = setup._setup(tmp_path)
    counts = []
    for _ in range(3):
        counts.append(actuator.execute(_heat()).futile_kills)
        setup._respawn(provider)
    assert counts == [1, 2, 3], counts
    assert 10 not in provider.killed, "a heat kill never takes the owner's tree"
    assert not list(clients.glob("*.stop")), "a heat kill never asks the owner to stop"


def test_G1b_memory_kills_still_escalate_and_report_the_count(tmp_path):
    setup = _ta.TestOwnerEscalation()
    actuator, provider, clients = setup._setup(tmp_path)
    counts = []
    for _ in range(3):
        counts.append(actuator.execute(_ram()).futile_kills)
        setup._respawn(provider)
    assert counts == [1, 2, 3] and 10 in provider.killed


def test_G2_an_escalation_that_kills_nothing_does_not_say_it_did(tmp_path, caplog):
    setup = _ta.TestOwnerEscalation()
    actuator, provider, clients = setup._setup(tmp_path, can_stop=False)
    provider.procs[10].cmdline = ("python", "-m", "kiroshi", "worker")
    actuator._never_cmdline = ("*kiroshi worker*",)
    with caplog.at_level(logging.INFO, logger="atfield"):
        for _ in range(3):
            actuator.execute(_ram())
            setup._respawn(provider)
    assert 10 not in provider.killed
    text = caplog.text
    assert "killing its tree" not in text and "killed its tree" not in text, text
    assert "nothing killable" in text, text


def test_G3_the_event_carries_the_count_and_every_cards_power(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(reporter, "_webhooks", lambda _sd: ["http://hub/atfield/event"])
    monkeypatch.setattr(reporter, "_ensure_worker", lambda: None)
    monkeypatch.setattr(reporter._send_queue, "put_nowait", lambda item: sent.append(item[1]))
    report = SimpleNamespace(kill_root=SimpleNamespace(pid=11, name="python.exe"), succeeded=True,
                             skipped_reason=None, owners=(), futile_kills=2)
    samples = {"gpu.0.power_w": SimpleNamespace(value=466.7), "gpu.1.power_w": SimpleNamespace(value=474.9),
               "gpu.1.mem_junction_temp_c": SimpleNamespace(value=92.0)}
    act = replace(_heat(), rule_name="vram-junction-hot[gpu.1.mem_junction_temp_c]",
                  signal="gpu.1.mem_junction_temp_c")
    reporter.report_kill(tmp_path, action=act, report=report, samples=samples)
    ev = sent[-1]
    assert ev["futile_kills"] == 2, ev
    assert ev["power_w"] == {"0": 466.7, "1": 474.9}, ev
    reporter.report_kill(tmp_path, action=act, report=report)            # callers without samples
    assert sent[-1]["power_w"] is None
