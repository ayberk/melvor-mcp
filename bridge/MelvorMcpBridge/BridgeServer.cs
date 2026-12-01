// SPDX-License-Identifier: AGPL-3.0-or-later
using System.Buffers.Text;
using System.Collections.Concurrent;
using System.Diagnostics.CodeAnalysis;
using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace MelvorMcpBridge;

public sealed class QueueEntry
{
    public required string EntryId { get; init; }
    [JsonIgnore]
    public required string CharacterUuid { get; init; }
    public required ActionSpec Action { get; init; }
    public StopConditionSpec? StopCondition { get; init; }
    public string Status { get; set; } = "queued";
}

internal interface ICharacterActionRequest
{
    string? CharacterUuid { get; }
    ActionSpec? Action { get; }
}

internal sealed record EnqueueRequest(
    string? CharacterUuid,
    ActionSpec? Action,
    StopConditionSpec? StopCondition,
    string? Position
) : ICharacterActionRequest;

internal sealed record StartRequest(string? CharacterUuid, ActionSpec? Action) : ICharacterActionRequest;

/// <summary>
/// Loopback-only HTTP/JSON server implementing bridge/PROTOCOL.md.
/// Marshals all game state reads and writes onto the Godot main thread via PumpMainThread().
/// </summary>
public sealed class BridgeServer
{
    private const string BridgeVersion = "0.1.0";
    private static readonly JsonSerializerOptions JsonOpts = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
    };

    private readonly MelvorGameAdapter _adapter;
    private readonly Action<string> _log;
    private readonly HttpListener _listener = new();
    private readonly ConcurrentQueue<Action> _mainThreadWork = new();
    private readonly List<QueueEntry> _queue = [];
    private readonly string _token;
    private readonly string _prefix;

    private int _nextEntryId = 1;
    private QueueEntry? _activeEntry;
    private DateTimeOffset _activeStartedAt;
    private long _activeStartActionCount;

    public BridgeServer(MelvorGameAdapter adapter, Action<string> log, int port = 47329)
    {
        _adapter = adapter;
        _log = log;
        _prefix = $"http://127.0.0.1:{port}/";
        _token = WriteSessionToken();
    }

    public void Start()
    {
        _listener.Prefixes.Add(_prefix);
        _listener.Start();
        _ = Task.Run(AcceptLoopAsync);
        _log($"MelvorMcpBridge listening on {_prefix}");
    }

    /// <summary>
    /// Must be called on the Godot main thread (e.g. from ModContext.Frame).
    /// </summary>
    public void PumpMainThread()
    {
        while (_mainThreadWork.TryDequeue(out var work))
        {
            work();
        }
        if (_adapter.IsOfflineProgressRunning())
        {
            return;
        }
        try
        {
            EvaluateActiveQueueStep();
        }
        catch (Exception ex)
        {
            // Never allow an unhandled exception to escape into MelvorModLoader's frame loop.
            _log($"Queue evaluation error: {ex.Message}");
            _activeEntry = null;
        }
    }

    private void EvaluateActiveQueueStep()
    {
        var activeUuid = _adapter.GetActiveCharacterUuid();

        if (_activeEntry is not null)
        {
            if (activeUuid is null || !string.Equals(activeUuid, _activeEntry.CharacterUuid, StringComparison.OrdinalIgnoreCase))
            {
                _activeEntry = null;
                return;
            }
            if (ShouldAdvance(_activeEntry))
            {
                _log($"Queue step complete: {_activeEntry.Action.TargetName}");
                _adapter.StopAction();
                _activeEntry = null;
            }
            else
            {
                return;
            }
        }

        if (_queue.Count == 0 || activeUuid is null)
        {
            return;
        }
        if (!string.Equals(activeUuid, _queue[0].CharacterUuid, StringComparison.OrdinalIgnoreCase))
        {
            return;
        }

        var next = _queue[0];
        _queue.RemoveAt(0);
        next.Status = "active";
        _activeEntry = next;
        _activeStartedAt = DateTimeOffset.UtcNow;
        _activeStartActionCount = _adapter.GetCompletedActionCounter();
        try
        {
            _adapter.StartAction(next.Action);
            _log($"Started queued step: {next.Action.Skill} -> {next.Action.TargetName}");
        }
        catch (Exception ex)
        {
            _log($"Failed to start queued step '{next.Action.TargetName}': {ex.Message}");
            _activeEntry = null;
        }
    }

    private bool ShouldAdvance(QueueEntry entry)
    {
        if (!_adapter.IsActionRunning())
        {
            return true;
        }
        var sc = entry.StopCondition;
        if (sc is null)
        {
            return false;
        }
        return sc.Type switch
        {
            "duration_seconds" => sc.Seconds is > 0 && (DateTimeOffset.UtcNow - _activeStartedAt).TotalSeconds >= sc.Seconds.Value,
            "actions_count" => sc.Count is > 0 && (_adapter.GetCompletedActionCounter() - _activeStartActionCount) >= sc.Count.Value,
            "skill_level" => sc.SkillId is not null && sc.Level is > 0 && _adapter.GetSkillLevel(sc.SkillId) >= sc.Level.Value,
            "item_quantity" => sc.ItemId is not null && sc.Quantity is > 0 && _adapter.GetItemQuantity(sc.ItemId) >= sc.Quantity.Value,
            _ => false,
        };
    }

    private async Task AcceptLoopAsync()
    {
        while (_listener.IsListening)
        {
            HttpListenerContext ctx;
            try
            {
                ctx = await _listener.GetContextAsync().ConfigureAwait(false);
            }
            catch (HttpListenerException)
            {
                break;
            }
            catch (ObjectDisposedException)
            {
                break;
            }
            _ = Task.Run(() => HandleRequestAsync(ctx));
        }
    }

    private async Task HandleRequestAsync(HttpListenerContext ctx)
    {
        try
        {
            var auth = ctx.Request.Headers["Authorization"];
            if (!IsBearerMatch(auth))
            {
                await WriteJsonAsync(ctx.Response, 401, new { error = "Invalid or missing bearer token" });
                return;
            }

            var method = ctx.Request.HttpMethod.ToUpperInvariant();
            var path = ctx.Request.Url?.AbsolutePath ?? "/";
            string? body = null;
            if (ctx.Request.HasEntityBody)
            {
                using var reader = new StreamReader(ctx.Request.InputStream, Encoding.UTF8);
                body = await reader.ReadToEndAsync().ConfigureAwait(false);
            }

            var (status, payload) = await RunOnMainThreadAsync(() => Dispatch(method, path, body)).ConfigureAwait(false);
            await WriteJsonAsync(ctx.Response, status, payload);
        }
        catch (Exception ex)
        {
            _log($"Bridge error: {ex.Message}");
            await WriteJsonAsync(ctx.Response, 500, new { error = ex.Message });
        }
    }

    private (int Status, object Payload) Dispatch(string method, string path, string? body)
    {
        if (method == "GET" && path == "/health")
        {
            return (200, new
            {
                ok = true,
                bridge_version = BridgeVersion,
                character_uuid = _adapter.GetActiveCharacterUuid(),
                current_action = _adapter.GetCurrentAction(),
                queue_length = _queue.Count,
            });
        }

        if (method == "GET" && path == "/queue")
        {
            var items = _activeEntry is not null ? new[] { _activeEntry }.Concat(_queue).ToList() : [.. _queue];
            return (200, new
            {
                character_uuid = _adapter.GetActiveCharacterUuid(),
                current_action = _adapter.GetCurrentAction(),
                queue = items,
            });
        }

        if (method == "POST" && path == "/queue")
        {
            if (!TryParseAuthorized<EnqueueRequest>(body, out var req, out var err))
            {
                return err;
            }
            var entry = new QueueEntry
            {
                EntryId = $"q_{_nextEntryId++}",
                CharacterUuid = req.CharacterUuid!,
                Action = req.Action!,
                StopCondition = req.StopCondition,
            };
            if (string.Equals(req.Position, "front", StringComparison.OrdinalIgnoreCase))
            {
                _queue.Insert(0, entry);
            }
            else
            {
                _queue.Add(entry);
            }
            return (200, new { ok = true, entry, queue_length = _queue.Count });
        }

        if (method == "DELETE" && path.StartsWith("/queue/", StringComparison.Ordinal))
        {
            var eid = path["/queue/".Length..];
            var removed = _queue.RemoveAll(e => e.EntryId == eid);
            if (removed == 0)
            {
                return (404, new { error = $"Queue entry '{eid}' not found" });
            }
            return (200, new { ok = true, removed_entry_id = eid, queue_length = _queue.Count });
        }

        if (method == "POST" && path == "/queue/clear")
        {
            var cleared = _queue.Count;
            _queue.Clear();
            return (200, new { ok = true, cleared });
        }

        if (method == "POST" && path == "/action/start")
        {
            if (!TryParseAuthorized<StartRequest>(body, out var req, out var err))
            {
                return err;
            }
            _activeEntry = null;
            _adapter.StartAction(req.Action!);
            return (200, new { ok = true, current_action = _adapter.GetCurrentAction() ?? req.Action! });
        }

        if (method == "POST" && path == "/action/stop")
        {
            var prev = _adapter.GetCurrentAction();
            _activeEntry = null;
            _adapter.StopAction();
            return (200, new { ok = true, stopped_action = prev });
        }

        return (404, new { error = $"Unknown endpoint {method} {path}" });
    }

    private bool TryParseAuthorized<T>(
        string? body,
        [NotNullWhen(true)] out T? req,
        out (int Status, object Payload) error) where T : ICharacterActionRequest
    {
        try
        {
            req = JsonSerializer.Deserialize<T>(body ?? "{}", JsonOpts);
        }
        catch (JsonException ex)
        {
            req = default;
            error = (400, new { error = $"Invalid JSON body: {ex.Message}" });
            return false;
        }
        if (req is null || req.Action is null || string.IsNullOrWhiteSpace(req.CharacterUuid))
        {
            error = (400, new { error = "Request must include 'character_uuid' and 'action'." });
            return false;
        }
        if (!string.Equals(req.CharacterUuid, _adapter.GetActiveCharacterUuid(), StringComparison.OrdinalIgnoreCase))
        {
            error = (409, new { error = "Active in-game character does not match requested character_uuid" });
            return false;
        }
        error = default;
        return true;
    }

    private Task<(int Status, object Payload)> RunOnMainThreadAsync(Func<(int, object)> fn)
    {
        var tcs = new TaskCompletionSource<(int, object)>(TaskCreationOptions.RunContinuationsAsynchronously);
        _mainThreadWork.Enqueue(() =>
        {
            try
            {
                tcs.SetResult(fn());
            }
            catch (Exception ex)
            {
                tcs.SetException(ex);
            }
        });
        return tcs.Task;
    }

    private bool IsBearerMatch(string? header)
    {
        if (string.IsNullOrEmpty(header) || !header.StartsWith("Bearer ", StringComparison.Ordinal))
        {
            return false;
        }
        var provided = Encoding.UTF8.GetBytes(header["Bearer ".Length..].Trim());
        var expected = Encoding.UTF8.GetBytes(_token);
        return CryptographicOperations.FixedTimeEquals(provided, expected);
    }

    private static string WriteSessionToken()
    {
        var overridePath = Environment.GetEnvironmentVariable("MELVOR_BRIDGE_TOKEN_FILE");
        string tokenPath;
        if (!string.IsNullOrWhiteSpace(overridePath))
        {
            tokenPath = Path.GetFullPath(overridePath);
        }
        else
        {
            var stateRoot = OperatingSystem.IsWindows()
                ? Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData)
                : (Environment.GetEnvironmentVariable("XDG_STATE_HOME")
                   ?? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".local", "state"));
            tokenPath = Path.Combine(stateRoot, "melvor-mcp", "bridge.token");
        }
        Directory.CreateDirectory(Path.GetDirectoryName(tokenPath)!);
        var token = Base64Url.EncodeToString(RandomNumberGenerator.GetBytes(32));
        File.WriteAllText(tokenPath, token + "\n", Encoding.UTF8);
        if (!OperatingSystem.IsWindows())
        {
            File.SetUnixFileMode(tokenPath, UnixFileMode.UserRead | UnixFileMode.UserWrite);
        }
        return token;
    }

    private static async Task WriteJsonAsync(HttpListenerResponse resp, int statusCode, object payload)
    {
        var bytes = JsonSerializer.SerializeToUtf8Bytes(payload, JsonOpts);
        resp.StatusCode = statusCode;
        resp.ContentType = "application/json; charset=utf-8";
        resp.ContentLength64 = bytes.Length;
        await resp.OutputStream.WriteAsync(bytes).ConfigureAwait(false);
        resp.Close();
    }
}
