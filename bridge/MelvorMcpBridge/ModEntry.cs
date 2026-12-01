// SPDX-License-Identifier: AGPL-3.0-or-later
using MelvorModLoader;

namespace MelvorMcpBridge;

/// <summary>
/// MelvorModLoader entry point for the optional MelvorMcpBridge companion mod.
/// </summary>
public sealed class ModEntry : IMod
{
    private const int DefaultPort = 47329;
    private BridgeServer? _server;

    public void OnLoad(ModContext ctx)
    {
        var adapter = new MelvorGameAdapter();
        _server = new BridgeServer(adapter, msg => ctx.Log(msg), ResolvePort(msg => ctx.Log(msg)));
        _server.Start();
        ctx.Frame += () => _server.PumpMainThread();
    }

    private static int ResolvePort(Action<string> log)
    {
        var raw = Environment.GetEnvironmentVariable("MELVOR_BRIDGE_URL");
        if (string.IsNullOrWhiteSpace(raw))
        {
            return DefaultPort;
        }
        if (Uri.TryCreate(raw.Trim(), UriKind.Absolute, out var uri)
            && uri.Scheme == Uri.UriSchemeHttp
            && (uri.IsLoopback || string.Equals(uri.Host, "localhost", StringComparison.OrdinalIgnoreCase))
            && uri.Port is > 0 and <= 65535)
        {
            return uri.Port;
        }
        log($"Ignoring invalid/non-loopback MELVOR_BRIDGE_URL '{raw}'; defaulting to port {DefaultPort}.");
        return DefaultPort;
    }
}
