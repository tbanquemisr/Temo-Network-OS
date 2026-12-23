"""Privacy and correctness of the optional read-only diagnostics."""
import json


def test_health_counts_conflicts_and_omits_client_identifiers():
    from network_health import lease_summary
    rows = """0 02:00:11:22:33:44 10.10.1.199 MyPrivatePhone *
105 02:00:11:22:33:46 10.10.1.199 name *
99 02:00:11:22:33:48 10.10.0.140 name *
bad 02:00:11:22:33:50 10.10.0.122 name *
0 4238 2001:db8::5 name *
duid 00:01:02"""
    report = lease_summary(rows,100)
    assert report == dict(active_macs=2, active_ips=1, conflicting_ips=1, expired=1, malformed_v4=1)
    assert not any(k in json.dumps(report) for k in ('10.10','MyPrivatePhone','02:00:11'))


def test_health_separates_dhcp_from_sqlite_and_does_not_export_logs():
    from network_health import log_summary
    lines = """sqlite3.OperationalError: database is locked
DHCPACK(enp2s0) 10.10.1.57 02:00:11:22:33:44 Personal-Phone
LAN usage drain failed
dnsmasq lease sync failed
DHCPDISCOVER(enp2s0) 02:00:11:22:33:44
DHCPNAK(enp2s0) 10.10.1.57 wrong network"""
    r = log_summary(lines)
    assert r["database_busy"]==r["lease_sync_errors"]==r["lan_write_errors"]==1
    assert r["ack"]==r["discover"]==r["nak"]==1 and r["offer"]==0
    assert not any(k in json.dumps(r) for k in ("10.10","02:00:11","Personal-Phone"))


def test_health_returns_unknown_when_sources_missing(monkeypatch,tmp_path):
    import network_health as n
    monkeypatch.setattr(n,"read_text",lambda path: None)
    monkeypatch.setattr(n,"command",lambda *cmd: None)
    result = n.collect()
    assert result["leases"] is None and result["recent_log_counts"] is None
    assert result["services"]["temo-dnsmasq.service"] is None
