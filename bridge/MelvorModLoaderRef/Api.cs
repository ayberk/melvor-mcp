// SPDX-License-Identifier: AGPL-3.0-or-later
namespace MelvorModLoader;

/// <summary>
/// Compile-time reference declarations matching falorfrozen-cmd/MelvorModLoader Loader/Api.cs.
/// Never deployed at runtime; the running game provides the real MelvorModLoader.dll.
/// </summary>
public interface IMod
{
    void OnLoad(ModContext ctx);
}

public sealed class ModContext
{
    public void Log(string message) { }

    public event Action Frame
    {
        add { }
        remove { }
    }
}

public static class GameAccess
{
    public static bool IsComputingOffline => false;
    public static GamesByMalcs.Melvor2.Game? CurrentGame => null;
}
