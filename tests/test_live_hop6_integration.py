"""Live Hop 6 integration test: Mosquitto 2.0 -> StreamCellControl -> Z3."""

from __future__ import annotations

import json
import socket
import subprocess
import textwrap
from pathlib import Path

import pytest

from sandbox_init.orchestrator import (
    build_default_sat_payloads,
    run_supervisor_chain,
)
from sandbox_init.trace import build_root_trace_context

REPO_ROOT = Path(__file__).resolve().parents[1]
MQTT_HOST = "127.0.0.1"
MQTT_PORT = 18883

_LIVE_HOP6_PROBE = textwrap.dedent(
    """
    import asyncio
    import contextlib
    import json
    import sys
    import time

    import aiomqtt
    from telemetry_ops.bitemporal_graph import BitemporalGraphStore
    from telemetry_ops.models import CellTopology
    from telemetry_ops.proto.telemetry.v1 import cell_pb2
    from telemetry_ops.transport import (
        CellControlServiceServicer,
        MqttGrpcBridge,
        create_grpc_server,
    )
    from telemetry_ops.verifier import CellInvariantVerifier


    async def _wait_for_tote(client, tote_id):
        async def _poll():
            async for msg in client.messages:
                raw = bytes(msg.payload) if isinstance(msg.payload, bytes) else b""
                cmd = cell_pb2.ActuatorCommand()
                cmd.ParseFromString(raw)
                if cmd.tote_id == tote_id:
                    return cmd
            raise AssertionError("Stream closed before command")

        return await asyncio.wait_for(_poll(), timeout=5.0)


    async def _wait_for_action(client, actions):
        async def _poll():
            async for msg in client.messages:
                raw = bytes(msg.payload) if isinstance(msg.payload, bytes) else b""
                cmd = cell_pb2.ActuatorCommand()
                cmd.ParseFromString(raw)
                if int(cmd.action) in actions:
                    return cmd
            raise AssertionError("Stream closed before action")

        return await asyncio.wait_for(_poll(), timeout=5.0)


    async def _run(traceparent):
        cell_id = "cell-munich-cold-01"
        topo = CellTopology(cell_id=cell_id)
        servicer = CellControlServiceServicer(
            topology=topo,
            verifier=CellInvariantVerifier(topology=topo),
            store=BitemporalGraphStore(":memory:"),
        )
        server, port = await create_grpc_server(servicer, listen_addr="127.0.0.1:0")
        bridge = MqttGrpcBridge(
            cell_id=cell_id,
            mqtt_host="127.0.0.1",
            mqtt_port=18883,
            grpc_target=f"127.0.0.1:{port}",
        )
        bridge_task = asyncio.create_task(bridge.run())
        try:
            async with aiomqtt.Client(hostname="127.0.0.1", port=18883) as probe:
                await probe.subscribe(bridge.command_topic)
                await asyncio.sleep(0.25)
                t0 = int(time.time() * 1000)
                f_env = cell_pb2.CellTelemetryEnvelope(
                    cell_id=cell_id,
                    traceparent=traceparent,
                    frame=cell_pb2.TelemetryFrame(
                        sensor_id="sens-hop6-live",
                        zone=cell_pb2.COLD_ZONE_CHILLED,
                        seq_no=1,
                        event_ts_ms=t0,
                        temperature_c=2.1,
                        humidity_pct=60.0,
                        belt_speed_mps=1.0,
                        sensor_healthy=True,
                    ),
                )
                await probe.publish(
                    f"telemetry/{cell_id}/frames",
                    f_env.SerializeToString(),
                )
                t_env = cell_pb2.CellTelemetryEnvelope(
                    cell_id=cell_id,
                    traceparent=traceparent,
                    tote_event=cell_pb2.ToteEvent(
                        tote_id="tote-hop6-live",
                        required_zone=cell_pb2.COLD_ZONE_CHILLED,
                        stage=cell_pb2.TOTE_STAGE_DIVERT_APPROACH,
                        gate_id=1,
                        position_m=1.5,
                        event_ts_ms=int(time.time() * 1000),
                        diverter_jammed=False,
                    ),
                )
                await probe.publish(
                    f"telemetry/{cell_id}/totes",
                    t_env.SerializeToString(),
                )
                cmd_ok = await _wait_for_tote(probe, "tote-hop6-live")
                ack_env = cell_pb2.CellTelemetryEnvelope(
                    cell_id=cell_id,
                    traceparent=traceparent,
                    actuator_ack=cell_pb2.ActuatorAck(
                        command_id=cmd_ok.command_id,
                        cell_id=cell_id,
                        gate_id=cmd_ok.target_gate_id,
                        accepted=True,
                        ack_ts_ms=cmd_ok.issued_ts_ms + 50,
                        reason="",
                        traceparent=traceparent,
                    ),
                )
                await probe.publish(
                    f"telemetry/{cell_id}/acks",
                    ack_env.SerializeToString(),
                )
                cmd_ack = await _wait_for_action(
                    probe,
                    {int(cell_pb2.ACTUATOR_ACTION_HEARTBEAT_OK)},
                )
                return {
                    "route_verdict": cmd_ok.z3_verdict,
                    "route_action": int(cmd_ok.action),
                    "route_traceparent": cmd_ok.traceparent,
                    "ack_verdict": cmd_ack.z3_verdict,
                    "ack_traceparent": cmd_ack.traceparent,
                }
        finally:
            bridge_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await bridge_task
            await server.stop(grace=0.5)


    print(json.dumps(asyncio.run(_run(sys.argv[1]))))
    """
).strip()


def _assert_mosquitto_reachable(host: str, port: int, timeout: float = 2.0) -> None:
    with socket.create_connection((host, port), timeout=timeout):
        return


@pytest.mark.integration
@pytest.mark.asyncio
async def test_live_hop6_mosquitto_grpc_z3_roundtrip(tmp_path: Path) -> None:
    """Exercise Hop 6 supervisor + live Mosquitto 2.0 -> gRPC -> Z3."""
    _assert_mosquitto_reachable(MQTT_HOST, MQTT_PORT)

    report = await run_supervisor_chain(
        scenario="sat-live-hop6",
        payloads=build_default_sat_payloads(),
        scratch_dir=tmp_path,
        short_circuit=True,
    )
    assert report.overall_status == "SAT"
    assert report.completed_hops == 7
    assert report.total_tools_discovered == 32
    assert "abstract_verify_cbom_pqc_readiness" in report.hops[1].discovered_tools
    assert "telemetry_verify_gate_occupancy" in report.hops[5].discovered_tools
    assert "fin_verify_lob_invariants" in report.hops[-1].discovered_tools

    tel_python = REPO_ROOT.parent / "telemetry-ops" / ".venv" / "bin" / "python"
    assert tel_python.is_file(), "Missing sibling telemetry-ops virtualenv"

    ctx = build_root_trace_context("live-hop6-mosquitto", deterministic=True)
    proc = subprocess.run(
        [str(tel_python), "-c", _LIVE_HOP6_PROBE, ctx.traceparent],
        cwd=REPO_ROOT.parent / "telemetry-ops",
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert proc.returncode == 0, f"Live Hop 6 probe failed: {proc.stderr}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["route_verdict"] == "SAT"
    assert payload["route_traceparent"] == ctx.traceparent
    assert payload["ack_verdict"] == "SAT"
    assert payload["ack_traceparent"] == ctx.traceparent
