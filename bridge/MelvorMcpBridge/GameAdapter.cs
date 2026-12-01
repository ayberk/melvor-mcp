// SPDX-License-Identifier: AGPL-3.0-or-later
using System.Reflection;
using System.Runtime.CompilerServices;
using GamesByMalcs.Melvor2;
using GamesByMalcs.Melvor2.Components.Actions;
using GamesByMalcs.Melvor2.Components.ArtisanAction;
using GamesByMalcs.Melvor2.Components.Characters;
using GamesByMalcs.Melvor2.Components.CombatAreas;
using GamesByMalcs.Melvor2.Components.CraftingAction;
using GamesByMalcs.Melvor2.Components.Experience;
using GamesByMalcs.Melvor2.Data;
using GamesByMalcs.Melvor2.Data.Items;
using GamesByMalcs.Melvor2.Entities;
using GamesByMalcs.Melvor2.Entities.Agility;
using GamesByMalcs.Melvor2.Entities.Astrology;
using GamesByMalcs.Melvor2.Entities.Bank;
using GamesByMalcs.Melvor2.Entities.Combat;
using GamesByMalcs.Melvor2.Entities.Cooking;
using GamesByMalcs.Melvor2.Entities.Firemaking;
using GamesByMalcs.Melvor2.Entities.Fishing;
using GamesByMalcs.Melvor2.Entities.Herblore;
using GamesByMalcs.Melvor2.Entities.Hunting;
using GamesByMalcs.Melvor2.Entities.Mining;
using GamesByMalcs.Melvor2.Entities.Thieving;
using GamesByMalcs.Melvor2.Entities.Woodcutting;
using GamesByMalcs.Melvor2.EventBus;
using GamesByMalcs.Melvor2.Saves;
using MelvorModLoader;

namespace MelvorMcpBridge;

public sealed record ActionSpec(
    string SkillId,
    string Skill,
    string TargetCategory,
    string TargetId,
    string TargetName
);

public sealed record StopConditionSpec(
    string Type,
    string? SkillId = null,
    int? Level = null,
    string? ItemId = null,
    int? Quantity = null,
    int? Seconds = null,
    int? Count = null
);

/// <summary>
/// Live bindings to GamesByMalcs.Melvor2.dll. All public methods must be called on the Godot main thread.
/// </summary>
public sealed class MelvorGameAdapter
{
    private static readonly Func<Guid>? s_getActiveSaveId = typeof(SaveManager)
        .GetProperty("ActiveSaveId", BindingFlags.Static | BindingFlags.NonPublic)?
        .GetMethod?
        .CreateDelegate<Func<Guid>>();

    private Game? _hookedGame;
    private AgilityEntity? _hookedAgility;
    private CombatEntity? _hookedCombat;
    private long _completedActions;

    [UnsafeAccessor(UnsafeAccessorKind.Method, Name = "get_EventBus")]
    private static extern GameEventBus GetEventBus(Game game);

    public bool IsOfflineProgressRunning() =>
        GameAccess.IsComputingOffline || (GameAccess.CurrentGame?.Flags.IsOffline ?? false);

    public string? GetActiveCharacterUuid()
    {
        if (GetLoadedGame() is null || !SaveManager.HasActiveSaveId || s_getActiveSaveId is null)
        {
            return null;
        }
        var guid = s_getActiveSaveId();
        return guid == Guid.Empty ? null : guid.ToString("D");
    }

    public ActionSpec? GetCurrentAction()
    {
        var game = GetLoadedGame();
        var active = game?.ActionManager.ActiveActions.FirstOrDefault(a => a.IsStarted);
        if (active is null)
        {
            return null;
        }

        IDescribedObject? desc = active.CurrentDescription;
        if (desc is null && active.Entity is CombatEntity combat)
        {
            desc = (IDescribedObject?)combat.Areas.SelectedEnemy ?? combat.Areas.CurrentArea?.Area;
        }
        if (desc is null)
        {
            return null;
        }

        return new ActionSpec(
            active.Entity.Id,
            active.Entity.LocalId,
            desc.GetType().Name,
            desc.Id,
            desc.DisplayName.Text
        );
    }

    public bool IsActionRunning()
    {
        var game = GetLoadedGame();
        return game is not null && game.ActionManager.ActiveActions.Any(a => a.IsStarted);
    }

    public long GetCompletedActionCounter()
    {
        GetLoadedGame();
        return Volatile.Read(ref _completedActions);
    }

    public void StartAction(ActionSpec action)
    {
        var game = GetLoadedGame() ?? throw new InvalidOperationException("No character save is currently loaded.");

        var current = GetCurrentAction();
        if (current is not null
            && string.Equals(current.SkillId, action.SkillId, StringComparison.OrdinalIgnoreCase)
            && string.Equals(current.TargetId, action.TargetId, StringComparison.OrdinalIgnoreCase))
        {
            return;
        }

        // Melvor 2 Select*/Start* methods toggle off if the target is already running; stop first for a clean transition.
        game.ActionManager.TryStopActive();

        if (!game.Entities.TryGetObjectById(action.SkillId, out var entity) || entity is null)
        {
            throw new InvalidOperationException($"Skill entity '{action.SkillId}' not found.");
        }

        if (entity is CombatEntity combat)
        {
            StartCombatAction(game, combat, action);
            return;
        }

        var actionComp = entity.Components.Values.OfType<ActionComponent>().FirstOrDefault()
            ?? throw new InvalidOperationException($"Entity '{action.SkillId}' does not have an ActionComponent.");

        switch (actionComp)
        {
            case WoodcuttingActionComponent wc:
                var wcRecipe = RequireObject<WoodcuttingRecipe>(game, action.TargetId);
                wc.SelectTree(RequireActive(wc.Trees, wcRecipe, action.TargetId));
                break;

            case MiningActionComponent mining:
                var rockRecipe = RequireObject<MiningRecipe>(game, action.TargetId);
                mining.SelectRock(RequireActive(mining.Rocks, rockRecipe, action.TargetId));
                break;

            case FishingActionComponent fishing:
                var fishRecipe = RequireObject<FishingRecipe>(game, action.TargetId);
                fishing.SelectRecipe(RequireActive(fishing.Recipes, fishRecipe, action.TargetId));
                break;

            case ThievingActionComponent thieving:
                var thievRecipe = RequireObject<ThievingRecipe>(game, action.TargetId);
                thieving.TryStartActiveRecipe(RequireActive(thieving.ActiveRecipes, thievRecipe, action.TargetId));
                break;

            case HuntingActionComponent hunting:
                StartHuntingAction(game, hunting, action);
                break;

            case AgilityActionComponent agility:
                StartAgilityAction(game, agility, action);
                break;

            case AstrologyActionComponent astrology:
                var constellation = RequireObject<AstrologyConstellation>(game, action.TargetId);
                astrology.StudyConstellation(RequireActive(astrology.ActiveConstellations, constellation, action.TargetId));
                break;

            case ArtisanActionComponent artisan:
                StartCraftingRecipe(artisan, game, action);
                break;

            case CookingActionComponent cooking:
                StartCraftingRecipe(cooking, game, action);
                break;

            case FiremakingActionComponent firemaking:
                StartCraftingRecipe(firemaking, game, action);
                break;

            case HerbloreActionComponent herblore:
                StartCraftingRecipe(herblore, game, action);
                break;

            default:
                throw new NotSupportedException($"Unsupported ActionComponent '{actionComp.GetType().Name}' for '{action.SkillId}'.");
        }

        if (!actionComp.IsStarted)
        {
            throw new InvalidOperationException($"Failed to start {action.Skill} target '{action.TargetName}' ({action.TargetId}); requirements or materials may be missing.");
        }
    }

    public void StopAction()
    {
        GetLoadedGame()?.ActionManager.TryStopActive();
    }

    public int GetItemQuantity(string itemId)
    {
        var game = GetLoadedGame();
        if (game is null
            || !game.Data.TryGetObject<Item>(itemId, out var item)
            || item is null
            || !game.Entities.TryGetObjectById("MelvorBase:Bank", out var bankObj)
            || bankObj is not BankEntity bank)
        {
            return 0;
        }
        return bank.Inventory.GetQuantity(item);
    }

    public int GetSkillLevel(string skillId)
    {
        var game = GetLoadedGame();
        if (game is not null
            && game.Entities.TryGetObjectById(skillId, out var entity)
            && entity is ILeveledEntity<ExperienceComponent> leveled)
        {
            return leveled.Experience.Level;
        }
        return 0;
    }

    private Game? GetLoadedGame()
    {
        if (GameAccess.IsComputingOffline)
        {
            return null;
        }
        var game = GameAccess.CurrentGame;
        if (game is not { IsSaveLoaded: true })
        {
            EnsureEventHooks(null);
            return null;
        }
        EnsureEventHooks(game);
        return game;
    }

    private void EnsureEventHooks(Game? game)
    {
        if (ReferenceEquals(_hookedGame, game))
        {
            return;
        }

        if (_hookedGame is not null)
        {
            try
            {
                GetEventBus(_hookedGame).ActionPerformed.Unsubscribe(OnActionPerformed);
            }
            catch
            {
                // Ignore if previous Game instance was already disposed.
            }
        }
        if (_hookedAgility is not null)
        {
            _hookedAgility.Action.CourseCompleted -= OnAgilityCourseCompleted;
            _hookedAgility = null;
        }
        if (_hookedCombat is not null)
        {
            _hookedCombat.Enemy.Killed -= OnCombatEnemyKilled;
            _hookedCombat.Areas.DungeonCompleted -= OnCombatDungeonCompleted;
            _hookedCombat = null;
        }

        _hookedGame = game;
        if (game is null)
        {
            return;
        }

        GetEventBus(game).ActionPerformed.Subscribe(OnActionPerformed);

        if (game.Entities.TryGetObjectById("MelvorBase:Agility", out var agObj) && agObj is AgilityEntity agility)
        {
            _hookedAgility = agility;
            agility.Action.CourseCompleted += OnAgilityCourseCompleted;
        }
        if (game.Entities.TryGetObjectById("MelvorBase:Combat", out var cbObj) && cbObj is CombatEntity combat)
        {
            _hookedCombat = combat;
            combat.Enemy.Killed += OnCombatEnemyKilled;
            combat.Areas.DungeonCompleted += OnCombatDungeonCompleted;
        }
    }

    private void OnActionPerformed(object? sender, ActionPerformedEventArgs e)
    {
        if (_hookedGame is { Flags.IsOffline: false } && !e.IsSubAction)
        {
            Interlocked.Increment(ref _completedActions);
        }
    }

    private void OnAgilityCourseCompleted(object? sender, AgilityCourseEventArgs e)
    {
        if (_hookedGame is { Flags.IsOffline: false })
        {
            Interlocked.Increment(ref _completedActions);
        }
    }

    private void OnCombatEnemyKilled(object? sender, EnemyKilledEventArgs e)
    {
        if (_hookedGame is { Flags.IsOffline: false } && _hookedCombat?.Areas.CurrentArea?.Area is not Dungeon)
        {
            Interlocked.Increment(ref _completedActions);
        }
    }

    private void OnCombatDungeonCompleted(object? sender, DungeonEventArgs e)
    {
        if (_hookedGame is { Flags.IsOffline: false })
        {
            Interlocked.Increment(ref _completedActions);
        }
    }

    private static void StartCombatAction(Game game, CombatEntity combat, ActionSpec action)
    {
        if (game.Data.TryGetObject<Dungeon>(action.TargetId, out var dungeon) && dungeon is not null)
        {
            var activeDungeon = RequireActive(combat.Areas.ActiveAreas, dungeon, action.TargetId);
            if (!activeDungeon.UnlockRequirements.AreMet)
            {
                throw new InvalidOperationException($"Dungeon '{action.TargetName}' ({action.TargetId}) is locked.");
            }
            combat.Areas.SelectDungeon(dungeon);
        }
        else if (game.Data.TryGetObject<CombatArea>(action.TargetId, out var area) && area is not null)
        {
            var activeArea = RequireActive(combat.Areas.ActiveAreas, area, action.TargetId);
            if (!activeArea.UnlockRequirements.AreMet)
            {
                throw new InvalidOperationException($"Combat area '{action.TargetName}' ({action.TargetId}) is locked.");
            }
            var firstEnemy = area.Enemies.FirstOrDefault()
                ?? throw new InvalidOperationException($"Combat area '{action.TargetName}' has no enemies.");
            combat.Areas.SelectEnemy(area, firstEnemy);
        }
        else
        {
            var enemy = RequireObject<Enemy>(game, action.TargetId);
            var areaCandidates = combat.Areas.ActiveAreas.Values
                .Where(a => a.Area is CombatArea ca && ca.Enemies.Contains(enemy))
                .ToList();
            if (areaCandidates.Count == 0)
            {
                throw new InvalidOperationException($"Enemy '{action.TargetName}' ({action.TargetId}) does not belong to any CombatArea.");
            }
            var unlocked = areaCandidates.FirstOrDefault(a => a.UnlockRequirements.AreMet)
                ?? throw new InvalidOperationException($"No unlocked CombatArea found for enemy '{action.TargetName}' ({action.TargetId}).");
            combat.Areas.SelectEnemy((CombatArea)unlocked.Area, enemy);
        }

        if (!combat.Action.IsStarted)
        {
            throw new InvalidOperationException($"Failed to start Combat for '{action.TargetName}' ({action.TargetId}).");
        }
    }

    private static void StartHuntingAction(Game game, HuntingActionComponent hunting, ActionSpec action)
    {
        var animal = RequireObject<HuntingAnimal>(game, action.TargetId);
        var active = RequireActive(hunting.Animals, animal, action.TargetId);
        if (!HuntingActionComponent.AreAnimalRequirementsMet(active))
        {
            throw new InvalidOperationException($"Hunting requirements not met for '{action.TargetName}' ({action.TargetId}).");
        }
        if (!active.TraplessEnabled && (active.SelectedTrap is null || hunting.Inventory.GetQuantity(active.SelectedTrap) <= 0))
        {
            var trap = active.CompatibleTraps.FirstOrDefault(t => hunting.Inventory.GetQuantity(t) > 0);
            if (trap is not null)
            {
                active.SelectTrap(trap);
            }
            else if (active.Animal.EnableTrapless && (active.Animal.TraplessRequirements?.AreMet ?? true))
            {
                active.EnableTrapless();
            }
        }
        hunting.SelectAnimal(active);
        hunting.StartTracking();
    }

    private static void StartAgilityAction(Game game, AgilityActionComponent agility, ActionSpec action)
    {
        var course = RequireObject<AgilityCourse>(game, action.TargetId);
        var active = RequireActive(agility.Courses, course, action.TargetId);
        if (active.SelectedPath is null)
        {
            var defaultPath = active.ActivePaths.Values.FirstOrDefault()
                ?? throw new InvalidOperationException($"Agility course '{action.TargetName}' has no paths.");
            active.SelectPath(defaultPath);
        }
        agility.SelectCourse(active);
    }

    private static void StartCraftingRecipe<TRecipe, TActiveRecipe>(
        CraftingActionComponent<TRecipe, TActiveRecipe> component,
        Game game,
        ActionSpec action)
        where TRecipe : class, ICraftingRecipe, INamespacedDataClass<TRecipe>
        where TActiveRecipe : class, IActiveCraftingRecipe
    {
        var recipe = RequireObject<TRecipe>(game, action.TargetId);
        var active = RequireActive(component.ActiveRecipes, recipe, action.TargetId);
        if (!component.AreRecipeRequirementsMet(active))
        {
            throw new InvalidOperationException($"Requirements not met for '{action.TargetName}' ({action.TargetId}).");
        }
        if (!component.CanCreateRecipe(active))
        {
            throw new InvalidOperationException($"Insufficient materials/costs to start '{action.TargetName}' ({action.TargetId}).");
        }
        component.SelectRecipe(active);
        component.StartCreating();
    }

    private static T RequireObject<T>(Game game, string id) where T : INamespacedObject
    {
        if (!game.Data.TryGetObject<T>(id, out var obj) || obj is null)
        {
            throw new InvalidOperationException($"Game data object '{id}' of type '{typeof(T).Name}' was not found.");
        }
        return obj;
    }

    private static TValue RequireActive<TKey, TValue>(IReadOnlyDictionary<TKey, TValue> map, TKey key, string targetId)
        where TKey : notnull
    {
        if (!map.TryGetValue(key, out var value))
        {
            throw new InvalidOperationException($"Target '{targetId}' is not registered in the active skill component.");
        }
        return value;
    }
}
