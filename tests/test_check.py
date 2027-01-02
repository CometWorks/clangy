from clangy.check import sandbox_problems
from clangy.config import BackendConfig, Config


async def test_missing_firejail_is_a_problem(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    config = Config(data_dir=tmp_path, backends=[BackendConfig(name="b", url="http://x/v1", model="m")])
    assert await sandbox_problems(config, tmp_path / "config.toml") == ["firejail installed"]


async def test_probe_checks_the_proxy(tmp_path, squid):
    from clangy.check import probe_sandbox
    from clangy.config import SandboxConfig

    sandbox = SandboxConfig(firejail=False, path="/usr/bin:/bin", proxy=f"127.0.0.1:{squid.port}")
    config = Config(
        data_dir=tmp_path, backends=[BackendConfig(name="b", url="http://x/v1", model="m")], sandbox=sandbox
    )
    # Unsandboxed, so only the proxy results are meaningful here; the network test would reach out, skip it
    results = await probe_sandbox(config, tmp_path / "config.toml", tmp_path / "check", network=False)
    assert results["proxy reachable"] and results["proxy blocks other sites"]
    squid.allowed.add("example.com")
    results = await probe_sandbox(config, tmp_path / "config.toml", tmp_path / "check2", network=False)
    assert not results["proxy blocks other sites"]


async def test_start_doesnt_wait_for_an_unreachable_site(tmp_path, squid, monkeypatch):
    """The proxy may take its whole timeout to reach a site; only the check whether it filters matters at the start."""
    from clangy import check
    from clangy.config import SandboxConfig

    monkeypatch.setattr(check, "PROBE", check.PROBE.replace('("1.1.1.1", 53)', '("127.0.0.1", 1)'))
    sandbox = SandboxConfig(firejail=False, path="/usr/bin:/bin", proxy=f"127.0.0.1:{squid.port}")
    config = Config(
        data_dir=tmp_path, backends=[BackendConfig(name="b", url="http://x/v1", model="m")], sandbox=sandbox
    )
    assert "proxy blocks other sites" not in await sandbox_problems(config, tmp_path / "config.toml")
    assert squid.requests == ["example.com:443"]
    squid.allowed.add("example.com")
    assert "proxy blocks other sites" in await sandbox_problems(config, tmp_path / "config.toml")


async def test_silent_proxy_is_unreachable_not_a_broken_probe(tmp_path):
    """At boot the proxy can't reach out yet; the probe must say so instead of crashing."""
    import socket

    from clangy.check import probe_sandbox
    from clangy.config import SandboxConfig

    with socket.create_server(("127.0.0.1", 0)) as silent:
        sandbox = SandboxConfig(firejail=False, path="/usr/bin:/bin", proxy=f"127.0.0.1:{silent.getsockname()[1]}")
        config = Config(
            data_dir=tmp_path, backends=[BackendConfig(name="b", url="http://x/v1", model="m")], sandbox=sandbox
        )
        results = await probe_sandbox(config, tmp_path / "config.toml", tmp_path / "check", network=False, timeout=1)
    assert results["proxy reachable"] is False
    assert results["proxy blocks other sites"]
