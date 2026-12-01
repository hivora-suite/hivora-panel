from typing import Any

from helpers import API, admin, nginx_host, wait_job


def by_key(graph: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {n["key"]: n for n in graph["nodes"]}


def test_topology_graph_declared_layer_and_layout(client: Any) -> None:
    admin(client)
    zones = [{"name": "Jeux", "color": "#d97706", "network_mode": "none"},
             {"name": "Administration2", "color": "#64748b", "network_mode": "shared"}]  # fmt: skip
    for z in zones:
        assert client.post(f"{API}/zones", json=z).status_code == 201

    # Minecraft publishes its game port publicly; Vaultwarden stays on the LAN, without zone.
    def deploy(template: str, name: str, inputs: dict[str, Any], zone: str | None = None) -> Any:
        body = {"template": template, "name": name, "inputs": inputs, "zone": zone}
        return client.post(f"{API}/apps", json=body).json()

    mc = deploy("minecraft", "cube", {"eula": True, "version": "1.21.1"}, "jeux")
    vw = deploy("vaultwarden", "Coffre", {"web_port": 8090})
    vpn = deploy("wireguard", "vpn", {"host": "vpn.example.org"})
    for d in (mc, vw, vpn):
        assert wait_job(client, d["job"]["id"])["status"] == "succeeded"
    job = client.put(f"{API}/apps/{vpn['app']['id']}/vpn/zones",
                     json={"zones": ["administration2"]}).json()  # fmt: skip
    assert wait_job(client, job["id"])["status"] == "succeeded"

    graph = client.get(f"{API}/topology").json()
    nodes = by_key(graph)
    cube = nodes[f"app:{mc['app']['id']}"]
    assert cube["parent"].startswith("zone:") and nodes[cube["parent"]]["label"] == "Jeux"
    assert any(p["exposure"] == "public" and p["port"] == 25565 for p in cube["ports"])
    assert nodes[f"app:{vw['app']['id']}"]["parent"] == "zone:none"
    assert {"source": "internet", "target": cube["key"], "kind": "exposed",
            "label": "25565/tcp"} in graph["edges"]  # fmt: skip
    vpn_edges = [e for e in graph["edges"] if e["kind"] == "vpn"]
    assert len(vpn_edges) == 1 and nodes[vpn_edges[0]["target"]]["label"] == "Administration2"
    codes = {(a["code"], a.get("app")) for a in graph["alerts"]}
    assert ("public_port", "cube") in codes  # published on every interface
    assert ("no_zone", "Coffre") in codes

    # Declared layer: a firewall linked to the Internet, then positions.
    fw = client.post(f"{API}/topology/nodes", json={"kind": "firewall", "label": "UFW"}).json()
    key = f"decl:{fw['id']}"
    link = {"source": "internet", "target": key, "label": "WAN"}
    edge = client.post(f"{API}/topology/edges", json=link).json()
    bad = client.post(f"{API}/topology/edges", json={"source": "rm -rf", "target": key})
    assert bad.status_code == 422
    layout = {"positions": {key: {"x": 10, "y": 20}, cube["key"]: {"x": 30.5, "y": 40}}}
    assert client.put(f"{API}/topology/layout", json=layout).status_code == 204
    graph = client.get(f"{API}/topology").json()
    assert by_key(graph)[key]["label"] == "UFW"
    assert graph["positions"][key] == {"x": 10, "y": 20, "w": None, "h": None}
    assert any(e.get("id") == edge["id"] for e in graph["edges"])

    client.put(f"{API}/topology/nodes/{fw['id']}", json={"kind": "router", "label": "Box"})
    assert by_key(client.get(f"{API}/topology").json())[key]["kind"] == "router"
    assert client.delete(f"{API}/topology/nodes/{fw['id']}").status_code == 204
    graph = client.get(f"{API}/topology").json()
    assert key not in by_key(graph) and key not in graph["positions"]
    assert not any(e.get("id") == edge["id"] for e in graph["edges"])  # its links went too


def test_declared_layer_edges_layout_errors_and_events(client: Any) -> None:
    """The declared layer's behaviour, pinned before its code moves to a service."""
    from helpers import code

    admin(client)
    bus = client.app.state.runtime.bus
    published: list[tuple[str, dict[str, Any]]] = []
    real_publish = bus.publish

    def spy(topic: str, **payload: Any) -> Any:
        published.append((topic, payload))
        return real_publish(topic, **payload)

    bus.publish = spy
    try:
        node = client.post(f"{API}/topology/nodes", json={"kind": "router", "label": "Box"}).json()
        assert ("topology.node_added", {"target": "Box", "kind": "router"}) in published
        key = f"decl:{node['id']}"

        # Links: removing one that exists or not both answer 204.
        edge = client.post(f"{API}/topology/edges",
                           json={"source": "internet", "target": key}).json()  # fmt: skip
        edges = client.get(f"{API}/topology").json()["edges"]
        assert any(e.get("id") == edge["id"] for e in edges)
        assert client.delete(f"{API}/topology/edges/{edge['id']}").status_code == 204
        edges = client.get(f"{API}/topology").json()["edges"]
        assert not any(e.get("id") == edge["id"] for e in edges)
        assert client.delete(f"{API}/topology/edges/999999").status_code == 204

        # Layout: zone sizes kept, keys cut to 40 characters, an empty map resets it.
        long_key = "zone:none" + "x" * 50
        layout = {"positions": {
            "zone:none": {"x": 1, "y": 2, "w": 300, "h": 200},
            long_key: {"x": 5, "y": 6},
        }}  # fmt: skip
        assert client.put(f"{API}/topology/layout", json=layout).status_code == 204
        positions = client.get(f"{API}/topology").json()["positions"]
        assert positions["zone:none"] == {"x": 1, "y": 2, "w": 300, "h": 200}
        assert positions[long_key[:40]] == {"x": 5, "y": 6, "w": None, "h": None}
        assert long_key not in positions
        reset = client.put(f"{API}/topology/layout", json={"positions": {}})
        assert reset.status_code == 204
        assert client.get(f"{API}/topology").json()["positions"] == {}

        # Unknown declared node: 404 topology_node_not_found, to edit or to remove.
        body = {"kind": "note", "label": "?"}
        missing = client.put(f"{API}/topology/nodes/999999", json=body)
        assert missing.status_code == 404 and code(missing) == "topology_node_not_found"
        missing = client.delete(f"{API}/topology/nodes/999999")
        assert missing.status_code == 404 and code(missing) == "topology_node_not_found"
        assert not any(t == "topology.node_removed" for t, _ in published)

        assert client.delete(f"{API}/topology/nodes/{node['id']}").status_code == 204
        assert ("topology.node_removed", {"target": "Box"}) in published
    finally:
        bus.publish = real_publish


def test_a_zone_reached_by_a_vpn_publishes_nothing(client: Any) -> None:
    import time

    import yaml
    from helpers import code

    admin(client)
    client.post(f"{API}/zones", json={"name": "Privé", "color": "#65a30d"})
    mc_body = {
        "template": "minecraft",
        "name": "cube",
        "inputs": {"eula": True, "version": "1.21.1"},
        "zone": "prive",
    }
    vpn_body: dict[str, Any] = {
        "template": "wireguard",
        "name": "vpn",
        "inputs": {"host": "vpn.example.org"},
    }
    mc = client.post(f"{API}/apps", json=mc_body).json()
    vpn = client.post(f"{API}/apps", json=vpn_body).json()
    for d in (mc, vpn):
        assert wait_job(client, d["job"]["id"])["status"] == "succeeded"
    mc_id, vpn_id = mc["app"]["id"], vpn["app"]["id"]

    def server() -> dict[str, Any]:
        text = client.get(f"{API}/apps/{mc_id}/compose").json()["compose_yaml"]
        return dict(yaml.safe_load(text)["services"]["server"])

    assert any(p["target"] == 25565 for p in server().get("ports", []))

    # Apps only: a VPN reaches zones (an "@app" from before is dropped).
    job = client.put(f"{API}/apps/{vpn_id}/vpn/zones", json={"zones": ["prive", "@cube"]}).json()
    assert wait_job(client, job["id"])["status"] == "succeeded"
    assert client.get(f"{API}/apps/{vpn_id}/vpn").json()["zones"] == ["prive"]
    zone = next(z for z in client.get(f"{API}/zones").json() if z["slug"] == "prive")
    assert (zone["network_mode"], zone["vpn"], zone["subnet"]) == ("shared", "vpn", "10.8.1.0/24")
    gw = client.app.state.runtime.gateway
    net = next(n for n in gw.networks if n.name == "hivora-zone-prive")
    assert net.subnets == ("10.8.1.0/24",)  # its own subnet, next to the VPN's

    # The zone's apps are redeployed: nothing of them is published on the host any more.
    deadline = time.monotonic() + 10
    while server().get("ports"):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert "25565/tcp" in server()["expose"]
    assert "game" not in client.get(f"{API}/apps/{mc_id}").json()["access"]
    graph = client.get(f"{API}/topology").json()
    zone_key = next(n["key"] for n in graph["nodes"] if n.get("slug") == "prive")
    assert {"source": f"app:{vpn_id}", "target": zone_key, "kind": "vpn",
            "label": "VPN"} in graph["edges"]  # fmt: skip
    assert not any(e["target"] == zone_key and e["source"] == "firewall" for e in graph["edges"])
    cube = next(n for n in graph["nodes"] if n["key"] == f"app:{mc_id}")
    assert cube["behind_vpn"] is True
    assert not any(e["kind"] == "exposed" and e["target"] == cube["key"] for e in graph["edges"])

    # Behind the VPN, the address shown is the app's own on the zone network, with the
    # port it listens on (Stirling PDF: 8080, published as 8081 elsewhere).
    from hivora.docker_gateway import ContainerInfo, ContainerState

    pdf = client.post(f"{API}/apps", json={"template": "stirling-pdf", "name": "pdf",
                                           "inputs": {}, "zone": "prive"}).json()  # fmt: skip
    assert wait_job(client, pdf["job"]["id"])["status"] == "succeeded"
    gw.put(ContainerInfo(
        id="pdf1", name="pdf-server-1", image="s", state=ContainerState.RUNNING,
        labels={"io.hivora.app": "pdf", "com.docker.compose.service": "server"},
        networks=("pdf_default", "hivora-zone-prive"), ips=("172.30.0.2", "10.8.1.7"),
    ), "start")  # fmt: skip
    deadline = time.monotonic() + 5
    while "web_vpn" not in (shown := client.get(f"{API}/apps/{pdf['app']['id']}").json()["access"]):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert shown == {"web_vpn": "http://10.8.1.7:8080"}
    node = next(n for n in client.get(f"{API}/topology").json()["nodes"] if n.get("slug") == "pdf")
    assert (node["behind_vpn"], node["vpn_address"]) == (True, "10.8.1.7")  # its card's pill
    assert node["address"] == "10.8.1.7"  # its zone's, not pdf_default's

    # A zone has one VPN; it keeps its network and cannot go while a VPN reaches it.
    other = client.post(
        f"{API}/apps",
        json={**vpn_body, "name": "vpn2", "inputs": {**vpn_body["inputs"], "vpn_port": 51821}},
    )
    assert wait_job(client, other.json()["job"]["id"])["status"] == "succeeded"
    taken = client.put(f"{API}/apps/{other.json()['app']['id']}/vpn/zones",
                       json={"zones": ["prive"]})  # fmt: skip
    assert taken.status_code == 409 and code(taken) == "vpn_zone_taken"
    edit = {"name": "Privé", "color": "#65a30d", "network_mode": "none"}
    assert client.put(f"{API}/zones/prive", json=edit).status_code == 409
    assert client.delete(f"{API}/zones/prive").status_code == 409


def test_each_hosted_site_is_a_node_linked_from_its_nginx(client: Any) -> None:
    admin(client)
    plain = client.post(f"{API}/apps", json={"template": "nginx", "name": "Simple",
                                             "inputs": {"web_port": 8191}}).json()  # fmt: skip
    assert wait_job(client, plain["job"]["id"])["status"] == "succeeded"
    host = nginx_host(client, "Vitrine", 8190)
    docs = client.post(f"{API}/apps/{host}/sites", json={"name": "Docs", "port": 8096}).json()
    assert wait_job(client, docs["config_job"]["id"])["status"] == "succeeded"

    graph = client.get(f"{API}/topology").json()
    sites = [n for n in graph["nodes"] if n["type"] == "site"]
    assert [(n["label"], n["main"], n["port"], n["enabled"]) for n in sites] == [
        ("Vitrine", True, 8190, True),
        ("Docs", False, 8096, True),
    ]  # the main one first
    app_key = f"app:{host}"
    nodes = by_key(graph)
    assert all(n["host"] == app_key and n["parent"] == nodes[app_key]["parent"] for n in sites)
    links = [(e["source"], e["target"], e["label"]) for e in graph["edges"] if e["kind"] == "site"]
    assert links == [(app_key, n["key"], f":{n['port']}") for n in sites]
    assert not any(n["host"] == f"app:{plain['app']['id']}" for n in sites)  # hosts no sites


def test_the_panel_in_the_zone_whose_network_it_joined(client: Any) -> None:
    from hivora.docker_gateway.models import ContainerInfo, ContainerState, PublishedPort

    admin(client)
    body = {"name": "Administration", "color": "#64748b", "network_mode": "shared"}
    assert client.post(f"{API}/zones", json=body).status_code == 201
    store = client.app.state.runtime.state.store
    # The host agent is Hivora's too, but not the panel; the panel on the LAN only: no node.
    store.upsert(ContainerInfo(id="agent", name="hivora-host-agent", image="hivora",
                               state=ContainerState.RUNNING,
                               labels={"io.hivora.self": "true", "io.hivora.agent": "host"},
                               networks=("hivora-zone-administration",),
                               ips=("10.254.254.9",)))  # fmt: skip
    lan = (PublishedPort(8443, "tcp", "192.168.1.10", 8443),)
    store.upsert(ContainerInfo(id="self", name="hivora", image="hivora", ports=lan,
                               state=ContainerState.RUNNING, labels={"io.hivora.self": "true"},
                               networks=("bridge",), ips=("172.17.0.2",)))  # fmt: skip
    assert "panel" not in by_key(client.get(f"{API}/topology").json())
    # VPN + LAN: on the Administration zone's network at its fixed address.
    store.upsert(ContainerInfo(id="self", name="hivora", image="hivora", ports=lan,
                               state=ContainerState.RUNNING, labels={"io.hivora.self": "true"},
                               networks=("bridge", "hivora-zone-administration"),
                               ips=("172.17.0.2", "10.254.254.254")))  # fmt: skip
    nodes = by_key(client.get(f"{API}/topology").json())
    panel = nodes["panel"]
    assert nodes[panel["parent"]]["label"] == "Administration" and panel["label"] == "Hivora"
    assert panel["address"] == "10.254.254.254"
    assert panel["ports"] == [{"port": 8443, "protocol": "tcp", "host_ip": "192.168.1.10"}]
