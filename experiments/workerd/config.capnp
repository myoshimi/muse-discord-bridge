using Workerd = import "/workerd/workerd.capnp";

# All fetch() calls stay inside workerd, including WebSocket upgrades.
const config :Workerd.Config = (
  services = [
    (name = "state", disk = (writable = true)),
    (name = "bridge", worker = (
      compatibilityDate = "2026-12-01",
      modules = [
        (name = "probe.js", esModule = embed "probe.js"),
        (name = "schema.js", esModule = embed "schema.js")
      ],
      durableObjectNamespaces = [
        (className = "Probe", uniqueKey = "local-bridge-probe", enableSql = true)
      ],
      durableObjectStorage = (localDisk = "state"),
      bindings = [(name = "PROBES", durableObjectNamespace = "Probe")],
      globalOutbound = "peer"
    )),
    (name = "peer", worker = (
      compatibilityDate = "2026-12-01",
      modules = [(name = "peer.js", esModule = embed "peer.js")],
      globalOutbound = "peer"
    ))
  ]
);
