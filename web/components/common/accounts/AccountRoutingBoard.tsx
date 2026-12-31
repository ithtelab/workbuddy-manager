'use client';

import {Fragment, useCallback, useEffect, useMemo, useRef, useState} from 'react';
import {
  ChevronDown,
  ChevronUp,
  CircleDot,
  GripVertical,
  HeartPulse,
  Loader2,
  MoreHorizontal,
  RefreshCw,
  Save,
  Settings2,
  Users,
} from 'lucide-react';
import {accountApi, errText} from '@/lib/api';
import {useI18n} from '@/lib/i18n/provider';
import {useRealm, type Realm} from '@/lib/realm-context';
import {notify} from '@/lib/toast';
import {
  accountTierLabel,
  ACCOUNT_PRIORITY_LEVELS,
  buildAccountTiers,
  accountWeightPercentages,
  canStepAccountPriority,
  clampAccountPriority,
  clampAccountWeight,
  collectAccountRoutingChanges,
  DEFAULT_ACCOUNT_ROUTING,
  parseAccountPriorityInput,
  stepAccountPriority,
  validateAccountRoutingDraft,
  validateAccountRoutingPolicy,
  type AccountRoutingConfig,
  type AccountRoutingDraft,
  type AccountRoutingMember,
  type AccountRoutingStrategy,
  type AccountRoutingFailover,
} from '@/lib/account-routing';
import type {Account} from '@/lib/types';
import {Button} from '@/components/ui/button';
import {Badge} from '@/components/ui/badge';
import {Input} from '@/components/ui/input';
import {Switch} from '@/components/ui/switch';
import {Select, SelectContent, SelectItem, SelectTrigger, SelectValue} from '@/components/ui/select';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle} from '@/components/animate-ui/radix/dialog';
import {AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle} from '@/components/ui/alert-dialog';

function accountStopped(a: Account): boolean {
  return a.disabled_by_panel === true || a.manual_disabled === true || a.disabled === true;
}

function toMember(a: Account): AccountRoutingMember {
  const stopped = accountStopped(a);
  const health = stopped
    ? 'disabled'
    : a.cooling || a.is_expired || a.healthy === false
        || a.realm_unavailable === true
      ? 'cooling'
      : a.needs_relogin || a.in_pool === false || a.poolUnknown
        || a.invalid_reason_code === 'ambiguous_identity'
        || a.invalid_reason_code === 'realm_unavailable' ? 'unknown' : 'healthy';
  return {
    file: a.file,
    uid: a.uid,
    nickname: a.nickname || '',
    credits: typeof a.credits === 'number' ? a.credits : null,
    weight: clampAccountWeight(a.weight),
    priority: clampAccountPriority(a.priority),
    enabled: !accountStopped(a),
    health,
  };
}

function draftFrom(members: AccountRoutingMember[]): AccountRoutingDraft {
  const priorities: Record<string, number> = {};
  const weights: Record<string, number> = {};
  const enabled: Record<string, boolean> = {};
  for (const m of members) {
    priorities[m.file] = m.priority;
    weights[m.file] = m.weight;
    enabled[m.file] = m.enabled;
  }
  return {priorities, weights, enabled};
}

function cloneDraft(d: AccountRoutingDraft): AccountRoutingDraft {
  return {priorities: {...d.priorities}, weights: {...d.weights}, enabled: {...d.enabled}};
}

function fixedTiers(tiers: ReturnType<typeof buildAccountTiers>) {
  const byPriority = new Map(tiers.map((t) => [t.priority, t]));
  for (const priority of ACCOUNT_PRIORITY_LEVELS) {
    if (!byPriority.has(priority)) byPriority.set(priority, {priority, members: []});
  }
  return [...byPriority.values()].sort((a, b) => b.priority - a.priority);
}

export function AccountRoutingBoard({
  upstreamId,
  realm: realmProp,
  onDirtyChange,
  onSaved,
}: {
  upstreamId?: number | null;
  realm?: Realm;
  onDirtyChange?: (dirty: boolean) => void;
  onSaved?: () => void;
}) {
  const {t} = useI18n();
  const {realm: contextRealm} = useRealm();
  const realm = realmProp ?? contextRealm;
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [saved, setSaved] = useState<AccountRoutingDraft | null>(null);
  const [draft, setDraft] = useState<AccountRoutingDraft | null>(null);
  const [policy, setPolicy] = useState<AccountRoutingConfig>(DEFAULT_ACCOUNT_ROUTING);
  const [savedPolicy, setSavedPolicy] = useState<AccountRoutingConfig>(DEFAULT_ACCOUNT_ROUTING);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [busyFile, setBusyFile] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [dragFile, setDragFile] = useState<string | null>(null);
  const [overTier, setOverTier] = useState<number | null>(null);
  const [menuFor, setMenuFor] = useState<string | null>(null);
  const [weightFor, setWeightFor] = useState<string | null>(null);
  const [weightValue, setWeightValue] = useState('');
  const [priorityFor, setPriorityFor] = useState<string | null>(null);
  const [priorityValue, setPriorityValue] = useState('');
  const [refreshConfirmOpen, setRefreshConfirmOpen] = useState(false);
  const menuRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!menuFor) return;
    const close = (event: PointerEvent) => {
      if (!menuRef.current?.contains(event.target as Node)) setMenuFor(null);
    };
    document.addEventListener('pointerdown', close);
    return () => document.removeEventListener('pointerdown', close);
  }, [menuFor]);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [resp, routing] = await Promise.all([
        accountApi.list(upstreamId),
        accountApi.routingConfig(),
      ]);
      // Only expose accounts of the realm currently selected on the page,
      // matching the classic account list (global/cn are separate pools).
      const realmAccounts = (resp.accounts || []).filter((a) => (a.realm ?? 'cn') === realm);
      const members = realmAccounts.map(toMember);
      const nextDraft = draftFrom(members);
      setAccounts(realmAccounts);
      setSaved(nextDraft);
      setDraft(cloneDraft(nextDraft));
      const nextPolicy = {...DEFAULT_ACCOUNT_ROUTING, ...routing};
      setPolicy(nextPolicy);
      setSavedPolicy(nextPolicy);
    } catch (e) {
      setError(errText(e));
    } finally {
      setLoading(false);
    }
  }, [upstreamId, realm]);

  useEffect(() => { void load(); }, [load]);

  const baseMembers = useMemo(() => accounts.map(toMember), [accounts]);
  const members = useMemo(() => baseMembers.map((m) => ({
    ...m,
    priority: draft?.priorities[m.file] ?? m.priority,
    weight: draft?.weights[m.file] ?? m.weight,
    enabled: draft?.enabled[m.file] ?? m.enabled,
  })), [baseMembers, draft]);
  const tiers = useMemo(() => fixedTiers(buildAccountTiers(members)), [members]);
  const shares = useMemo(() => accountWeightPercentages(tiers, draft?.weights ?? {}), [tiers, draft?.weights]);
  const changes = useMemo(
    () => (saved && draft ? collectAccountRoutingChanges(saved, draft, baseMembers) : []),
    [saved, draft, baseMembers],
  );
  const policyChanged = useMemo(
    () => JSON.stringify(policy) !== JSON.stringify(savedPolicy),
    [policy, savedPolicy],
  );
  const dirty = changes.length > 0 || policyChanged;
  useEffect(() => { onDirtyChange?.(dirty); }, [dirty, onDirtyChange]);

  const requestRefresh = () => {
    if (dirty) setRefreshConfirmOpen(true);
    else void load();
  };

  const updatePriority = (file: string, priority: number) => {
    setDraft((current) => current ? {
      ...current,
      priorities: {...current.priorities, [file]: clampAccountPriority(priority)},
    } : current);
  };

  const applyDrop = (file: string, priority: number) => {
    updatePriority(file, priority);
    setDragFile(null);
    setOverTier(null);
  };

  const handleStep = (file: string, direction: 'up' | 'down') => {
    if (!draft) return;
    setDraft((current) => current ? {
      ...current,
      priorities: stepAccountPriority(current.priorities, file, direction, members),
    } : current);
  };

  const openWeight = (file: string) => {
    setWeightFor(file);
    setWeightValue(String(draft?.weights[file] ?? baseMembers.find((m) => m.file === file)?.weight ?? 1));
  };

  const applyWeight = () => {
    if (!weightFor) return;
    const value = Number(weightValue.trim());
    if (!Number.isFinite(value) || value <= 0 || value < 0.1 || value > 100) {
      notify.warn(t('accountRouting.weightInvalid'));
      return;
    }
    setDraft((current) => current ? {
      ...current,
      weights: {...current.weights, [weightFor]: value},
    } : current);
    setWeightFor(null);
  };

  const openPriority = (file: string) => {
    setPriorityFor(file);
    setPriorityValue(String(draft?.priorities[file] ?? 0));
  };

  const applyPriority = () => {
    if (!priorityFor) return;
    const value = parseAccountPriorityInput(priorityValue);
    if (value === null) {
      notify.warn(t('accountRouting.priorityInvalid'));
      return;
    }
    updatePriority(priorityFor, value);
    setPriorityFor(null);
  };

  const toggleEnabled = async (member: AccountRoutingMember) => {
    if (busyFile) return;
    setBusyFile(member.file);
    try {
      const result = await accountApi.setDisabled(member.file, member.enabled, upstreamId);
      if (result.ok === false) {
        notify.warn(result.message || t('accountRouting.toggleFailed'));
        return;
      }
      setAccounts((prev) => prev.map((a) => a.file === member.file ? {
        ...a,
        disabled_by_panel: member.enabled ? true : false,
        manual_disabled: member.enabled ? true : false,
        disabled: member.enabled ? true : false,
      } : a));
      setDraft((current) => current ? {
        ...current,
        enabled: {...current.enabled, [member.file]: !member.enabled},
      } : current);
      setSaved((current) => current ? {
        ...current,
        enabled: {...current.enabled, [member.file]: !member.enabled},
      } : current);
      notify.ok(member.enabled
        ? t('accountRouting.disabledSaved')
        : t('accountRouting.enabledSaved'));
      onSaved?.();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusyFile(null);
    }
  };

  const discard = () => {
    if (!saved) return;
    setDraft(cloneDraft(saved));
    setPolicy(savedPolicy);
  };

  const save = async () => {
    if (!draft || !saved || saving || busyFile) return;
    const validation = validateAccountRoutingDraft(draft, members);
    if (validation) {
      notify.warn(validation);
      return;
    }
    const policyError = validateAccountRoutingPolicy(policy);
    if (policyError) {
      notify.warn(policyError);
      return;
    }
    setSaving(true);
    const nextSaved = cloneDraft(saved);
    const savedPriorityFiles = new Set<string>();
    const savedWeights = new Map<string, number>();
    const errors: string[] = [];
    try {
      const priorityItems = baseMembers
        .filter((m) => (saved.priorities[m.file] ?? m.priority) !== (draft.priorities[m.file] ?? m.priority))
        .map((m) => ({file: m.file, priority: draft.priorities[m.file] ?? m.priority}));
      if (priorityItems.length > 0) {
        try {
          const res = await accountApi.savePriorities(priorityItems, upstreamId);
          const answered = new Set<string>();
          for (const item of res.results) {
            answered.add(item.file);
            if (item.ok) {
              nextSaved.priorities[item.file] = item.priority ?? draft.priorities[item.file] ?? 0;
              savedPriorityFiles.add(item.file);
            } else {
              errors.push(`${item.file}: ${item.error || t('accountRouting.partialFailed')}`);
            }
          }
          for (const item of priorityItems) {
            if (!answered.has(item.file)) {
              errors.push(`${item.file}: ${t('accountRouting.partialFailed')}`);
            }
          }
        } catch (e) {
          errors.push(`${t('accountRouting.priorityLabel')}: ${errText(e)}`);
        }
      }
      for (const m of baseMembers) {
        const prevW = saved.weights[m.file] ?? m.weight;
        const nextW = draft.weights[m.file] ?? prevW;
        if (prevW === nextW) continue;
        try {
          const res = await accountApi.setWeight(m.file, nextW === 1 ? 0 : nextW, upstreamId);
          const applied = res.weight > 0 ? clampAccountWeight(res.weight) : 1;
          nextSaved.weights[m.file] = applied;
          savedWeights.set(m.file, applied);
        } catch (e) {
          errors.push(`${m.nickname || m.file}: ${errText(e)}`);
        }
      }
      if (policyChanged) {
        try {
          const res = await accountApi.saveRoutingConfig(policy);
          const savedPolicyNext = {...DEFAULT_ACCOUNT_ROUTING, ...res};
          setSavedPolicy(savedPolicyNext);
          setPolicy(savedPolicyNext);
        } catch (e) {
          errors.push(`${t('accountRouting.policyTitle')}: ${errText(e)}`);
        }
      }
      setSaved(nextSaved);
      if (errors.length === 0) {
        setDraft(cloneDraft(nextSaved));
        notify.ok(t('accountRouting.saved', {count: String(changes.length + (policyChanged ? 1 : 0))}));
        onSaved?.();
      } else {
        // 失败项保留草稿；仅把本次已成功的项同步回草稿，避免误标为未保存或丢失失败项。
        setDraft((current) => {
          if (!current) return current;
          const next = cloneDraft(current);
          for (const file of savedPriorityFiles) {
            const value = nextSaved.priorities[file];
            if (value !== undefined) next.priorities[file] = value;
          }
          for (const [file, value] of savedWeights) {
            next.weights[file] = value;
          }
          return next;
        });
        notify.err(t('accountRouting.saveFailed', {message: errors.join('; ')}));
        // 成功项也必须刷新账号列表（weight 等），供后续再次保存基于新基准确认。
        onSaved?.();
      }
    } finally {
      setSaving(false);
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center gap-2 rounded-[20px] bg-muted py-12 text-xs text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" />
        {t('accountRouting.loading')}
      </div>
    );
  }
  if (error) {
    return (
      <div className="space-y-3 rounded-[20px] bg-muted p-4 text-xs">
        <div className="text-destructive">{t('accountRouting.loadFailed', {message: error})}</div>
        <Button variant="outline" size="sm" className="rounded-full" onClick={() => void load()}>
          <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
          {t('accountRouting.refresh')}
        </Button>
      </div>
    );
  }
  if (!draft || !saved) return null;

  const stoppedCount = members.filter((m) => !m.enabled).length;

  return (
    <div className="space-y-4 pb-24">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="flex items-center gap-2 text-sm font-semibold">
            <Users className="h-4 w-4" />
            {t('accountRouting.title')}
          </div>
          <p className="mt-1 text-xs leading-5 text-muted-foreground">{t('accountRouting.subtitle')}</p>
        </div>
        <Button variant="outline" size="sm" className="h-8 rounded-full" onClick={requestRefresh}>
          <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
          {t('accountRouting.refresh')}
        </Button>
      </div>

      <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_300px]">
        <section className="rounded-[20px] bg-muted p-4" aria-label={t('accountRouting.title')}>
          <div className="mb-4 flex flex-wrap items-center gap-3">
            <span className="flex items-center gap-2 text-sm font-medium">
              <span className="h-2.5 w-2.5 rounded-full bg-emerald-500 shadow-[0_0_0_4px_rgba(16,185,129,0.16)]" />
              {t('accountRouting.entry')}
            </span>
            <span className="text-[11px] text-muted-foreground">
              {t('accountRouting.entrySummary', {
                total: String(members.length),
                stopped: String(stoppedCount),
              })}
            </span>
          </div>

          {members.length === 0 ? (
            <EmptyState icon={Users} title={t('accountRouting.emptyTitle')} description={t('accountRouting.emptyDesc')} />
          ) : (
            <ol className="relative space-y-3 pl-6">
              <span aria-hidden className="absolute bottom-2 left-2 top-2 w-px bg-border" />
              {(() => {
                // 只有最高可用层承接流量：上层全部不可用时才轮到下一层。
                let activeAssigned = false;
                return tiers.map((tier, tierIndex) => {
                const label = accountTierLabel(tier.priority);
                const hasHealthy = tier.members.some((m) => m.enabled && m.health === 'healthy');
                const isActive = !activeAssigned && hasHealthy;
                if (isActive) activeAssigned = true;
                return (
                  <Fragment key={tier.priority}>
                    {tierIndex > 0 && (
                      <li
                        onDragOver={(event) => {
                          if (!dragFile) return;
                          event.preventDefault();
                          setOverTier(-tierIndex);
                        }}
                        onDrop={(event) => {
                          event.preventDefault();
                          if (dragFile) applyDrop(dragFile, tier.priority);
                        }}
                        className={`relative -my-1 flex min-h-4 items-center text-[10px] text-muted-foreground ${
                          overTier === -tierIndex ? 'min-h-7 text-emerald-600 dark:text-emerald-400' : ''
                        }`}>
                        {t('accountRouting.tierConnector')}
                      </li>
                    )}
                    <li
                      onDragOver={(event) => {
                        if (!dragFile) return;
                        event.preventDefault();
                        setOverTier(tierIndex);
                      }}
                      onDragLeave={(event) => {
                        if (event.currentTarget.contains(event.relatedTarget as Node | null)) return;
                        setOverTier((current) => current === tierIndex ? null : current);
                      }}
                      onDrop={(event) => {
                        event.preventDefault();
                        if (dragFile) applyDrop(dragFile, tier.priority);
                      }}
                      className={`relative rounded-2xl border p-3 transition-colors ${
                        overTier === tierIndex
                          ? 'border-emerald-500/70 bg-emerald-500/5'
                          : isActive ? 'border-emerald-500/50 bg-background' : 'border-border bg-background/60'
                      }`}>
                      <span aria-hidden className={`absolute -left-[1.05rem] top-5 h-2.5 w-2.5 rounded-full ${
                        isActive ? 'bg-emerald-500' : 'border border-muted-foreground/50 bg-background'
                      }`} />
                      <div className="mb-2 flex flex-wrap items-center gap-2">
                        <span className={`grid h-5 w-5 place-items-center rounded-full text-[10px] font-semibold ${
                          isActive ? 'bg-emerald-500 text-white' : 'bg-muted text-muted-foreground'
                        }`}>{tierIndex + 1}</span>
                        <span className="text-xs font-semibold">
                          {label.kind === 'primary'
                            ? t('accountRouting.tierPrimary')
                            : label.kind === 'backup'
                              ? t('accountRouting.tierBackup', {index: String(label.index)})
                              : t('accountRouting.tierCustom', {priority: String(tier.priority)})}
                        </span>
                        <span className="text-[11px] text-muted-foreground">
                          {t('accountRouting.tierPriority', {priority: String(tier.priority)})}
                        </span>
                        <span className={`ml-auto flex items-center gap-1 text-[11px] ${
                          isActive ? 'text-emerald-600 dark:text-emerald-400' : 'text-muted-foreground'
                        }`}>
                          <CircleDot className="h-3 w-3" />
                          {isActive ? t('accountRouting.tierActive') : t('accountRouting.tierStandby')}
                        </span>
                      </div>
                      {tier.members.length === 0 ? (
                        <div className="rounded-xl border border-dashed border-border px-3 py-4 text-center text-[11px] text-muted-foreground">
                          {t('accountRouting.tierEmpty')}
                        </div>
                      ) : (
                        <div className="space-y-2">
                          {tier.members.map((member) => {
                            const isMenuOpen = menuFor === member.file;
                            const percent = shares[member.file] ?? 0;
                            return (
                              <div key={member.file}
                                   draggable
                                   data-account-file={member.file}
                                   onDragStart={(event) => {
                                     event.dataTransfer.effectAllowed = 'move';
                                     event.dataTransfer.setData('text/plain', member.file);
                                     setDragFile(member.file);
                                   }}
                                   onDragEnd={() => { setDragFile(null); setOverTier(null); }}
                                   className={`flex min-w-0 flex-wrap items-center gap-2 rounded-xl border bg-background px-2.5 py-2.5 sm:flex-nowrap ${
                                     member.enabled && member.health === 'healthy'
                                       ? 'border-emerald-500/40'
                                       : 'border-border opacity-85'
                                   }`}>
                                <span className="hidden cursor-grab text-muted-foreground sm:inline-flex" aria-hidden>
                                  <GripVertical className="h-4 w-4" />
                                </span>
                                <span className="grid h-7 w-7 shrink-0 place-items-center rounded-lg bg-blue-500/10 text-[10px] font-semibold text-blue-600 dark:text-blue-400">
                                  {(member.nickname || member.uid || '?').slice(0, 1).toUpperCase()}
                                </span>
                                <div className="min-w-0 flex-1">
                                  <div className="flex min-w-0 items-center gap-1.5">
                                    <span className="truncate text-xs font-medium">{member.nickname || t('accountRouting.unnamed')}</span>
                                    <span className="shrink-0 font-mono text-[10px] text-muted-foreground">
                                      {t('accountRouting.uidTail', {tail: member.uid.slice(-4)})}
                                    </span>
                                    {!member.enabled && (
                                      <Badge variant="secondary" className="text-[10px]">{t('accountRouting.stateDisabled')}</Badge>
                                    )}
                                    {member.health === 'cooling' && (
                                      <Badge variant="destructive" className="text-[10px]">{t('accountRouting.stateCooling')}</Badge>
                                    )}
                                    {member.health === 'unknown' && (
                                      <Badge variant="outline" className="text-[10px]">{t('accountRouting.stateUnknown')}</Badge>
                                    )}
                                  </div>
                                  <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[10px] text-muted-foreground">
                                    <span>{t('accountRouting.credits', {value: member.credits === null ? '—' : String(member.credits)})}</span>
                                    <span>·</span>
                                    <span>{t('accountRouting.weight', {value: String(member.weight)})}</span>
                                    <span>·</span>
                                    <span>{t('accountRouting.health')}: {member.health === 'healthy'
                                      ? t('accountRouting.stateHealthy')
                                      : member.health === 'cooling'
                                        ? t('accountRouting.stateCooling')
                                        : member.health === 'disabled'
                                          ? t('accountRouting.stateDisabled')
                                          : t('accountRouting.stateUnknown')}</span>
                                  </div>
                                </div>
                                <span className="ml-auto shrink-0 text-[11px] font-medium tabular-nums text-emerald-600 dark:text-emerald-400">
                                  {t('accountRouting.weightPercent', {percent: String(percent)})}
                                </span>
                                <div className="flex shrink-0 items-center gap-0.5">
                                  <Button variant="ghost" size="icon" className="h-8 w-7 rounded-lg sm:hidden"
                                          aria-label={t('accountRouting.moveUp')}
                                          disabled={!canStepAccountPriority(draft.priorities, member.file, 'up', members)}
                                          onClick={() => handleStep(member.file, 'up')}>
                                    <ChevronUp className="h-3.5 w-3.5" />
                                  </Button>
                                  <Button variant="ghost" size="icon" className="h-8 w-7 rounded-lg sm:hidden"
                                          aria-label={t('accountRouting.moveDown')}
                                          disabled={!canStepAccountPriority(draft.priorities, member.file, 'down', members)}
                                          onClick={() => handleStep(member.file, 'down')}>
                                    <ChevronDown className="h-3.5 w-3.5" />
                                  </Button>
                                  <div className="relative" ref={isMenuOpen ? menuRef : undefined}>
                                    <Button variant="ghost" size="icon" className="h-8 w-7 rounded-lg"
                                            aria-label={t('accountRouting.memberActions', {name: member.nickname || member.uid.slice(-4)})}
                                            aria-haspopup="menu" aria-expanded={isMenuOpen}
                                            onClick={() => setMenuFor(isMenuOpen ? null : member.file)}>
                                      <MoreHorizontal className="h-4 w-4" />
                                    </Button>
                                    {isMenuOpen && (
                                      <div role="menu" className="absolute right-0 top-9 z-30 w-44 rounded-xl border border-border bg-popover p-1 shadow-lg">
                                        <button type="button" role="menuitem"
                                                disabled={!canStepAccountPriority(draft.priorities, member.file, 'up', members)}
                                                className="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left text-xs hover:bg-muted disabled:opacity-40"
                                                onClick={() => { setMenuFor(null); handleStep(member.file, 'up'); }}>
                                          <ChevronUp className="h-3.5 w-3.5" />
                                          {t('accountRouting.moveUp')}
                                        </button>
                                        <button type="button" role="menuitem"
                                                disabled={!canStepAccountPriority(draft.priorities, member.file, 'down', members)}
                                                className="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left text-xs hover:bg-muted disabled:opacity-40"
                                                onClick={() => { setMenuFor(null); handleStep(member.file, 'down'); }}>
                                          <ChevronDown className="h-3.5 w-3.5" />
                                          {t('accountRouting.moveDown')}
                                        </button>
                                        <button type="button" role="menuitem"
                                                className="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left text-xs hover:bg-muted"
                                                onClick={() => { setMenuFor(null); openWeight(member.file); }}>
                                          <Settings2 className="h-3.5 w-3.5" />
                                          {t('accountRouting.editWeight')}
                                        </button>
                                        <button type="button" role="menuitem"
                                                className="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left text-xs hover:bg-muted"
                                                onClick={() => { setMenuFor(null); openPriority(member.file); }}>
                                          <Settings2 className="h-3.5 w-3.5" />
                                          {t('accountRouting.editPriority')}
                                        </button>
                                        <div className="my-1 h-px bg-border" />
                                        <button type="button" role="menuitem"
                                                disabled={saving || busyFile === member.file}
                                                className="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left text-xs hover:bg-muted disabled:opacity-40"
                                                onClick={() => { setMenuFor(null); void toggleEnabled(member); }}>
                                          {busyFile === member.file
                                            ? <Loader2 className="h-3.5 w-3.5 animate-spin" />
                                            : <CircleDot className="h-3.5 w-3.5" />}
                                          {member.enabled ? t('accountRouting.disable') : t('accountRouting.enable')}
                                        </button>
                                      </div>
                                    )}
                                  </div>
                                </div>
                              </div>
                            );
                          })}
                        </div>
                      )}
                    </li>
                  </Fragment>
                );
              });
              })()}
              <li className="relative flex min-h-8 items-center gap-2 pl-1 text-[11px] text-muted-foreground">
                <span aria-hidden className="absolute -left-[1.05rem] top-1/2 h-2 w-2 -translate-y-1/2 rounded-full border border-muted-foreground/50 bg-background" />
                {t('accountRouting.tierExhausted')}
                <span className="text-muted-foreground/80">{t('accountRouting.tierExhaustedDesc')}</span>
              </li>
            </ol>
          )}
        </section>

        <aside className="space-y-4">
          <div className="rounded-[20px] bg-muted p-4">
            <div className="mb-1 flex items-center gap-2 text-sm font-medium">
              <Settings2 className="h-4 w-4" />
              {t('accountRouting.policyTitle')}
            </div>
            <p className="mb-3 text-[11px] leading-4 text-muted-foreground">{t('accountRouting.policySubtitle')}</p>
            <div className="space-y-3">
              <label className="block space-y-1.5">
                <span className="text-[11px] font-medium">{t('accountRouting.strategyLabel')}</span>
                <Select value={policy.strategy} onValueChange={(v) => setPolicy({...policy, strategy: v as AccountRoutingStrategy})}>
                  <SelectTrigger className="h-8 w-full rounded-full bg-background text-xs" aria-label={t('accountRouting.strategyLabel')}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="round_robin">{t('accountRouting.strategyRoundRobin')}</SelectItem>
                    <SelectItem value="weighted_round_robin">{t('accountRouting.strategyWeighted')}</SelectItem>
                    <SelectItem value="priority_fill">{t('accountRouting.strategyPriorityFill')}</SelectItem>
                  </SelectContent>
                </Select>
                <span className="block text-[10px] leading-4 text-muted-foreground">
                  {t('accountRouting.strategyHint')}
                </span>
              </label>
              <div className="flex items-center justify-between gap-2 rounded-xl bg-background/70 px-2.5 py-2">
                <div className="min-w-0">
                  <div className="text-[11px] font-medium">{t('accountRouting.affinityLabel')}</div>
                  <div className="text-[10px] leading-4 text-muted-foreground">{t('accountRouting.affinityHint')}</div>
                </div>
                <Switch checked={policy.affinity} aria-label={t('accountRouting.affinityLabel')}
                        onCheckedChange={(affinity) => setPolicy({...policy, affinity})} />
              </div>
              <label className="block space-y-1.5">
                <span className="text-[11px] font-medium">{t('accountRouting.affinityTtlLabel')}</span>
                <Input className="h-8 rounded-xl bg-background text-xs tabular-nums" inputMode="numeric"
                       aria-label={t('accountRouting.affinityTtlLabel')}
                       value={String(policy.affinity_ttl_seconds)}
                       onChange={(e) => {
                         const n = Number(e.target.value.replace(/[^\d]/g, ''));
                         setPolicy({...policy, affinity_ttl_seconds: Number.isFinite(n) ? n : 0});
                       }} />
                <span className="block text-[10px] text-muted-foreground">{t('accountRouting.affinityTtlHint')}</span>
              </label>
              <label className="block space-y-1.5">
                <span className="text-[11px] font-medium">{t('accountRouting.failoverLabel')}</span>
                <Select value={policy.failover} onValueChange={(v) => setPolicy({...policy, failover: v as AccountRoutingFailover})}>
                  <SelectTrigger className="h-8 w-full rounded-full bg-background text-xs" aria-label={t('accountRouting.failoverLabel')}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="tier_fallback">{t('accountRouting.failoverTier')}</SelectItem>
                    <SelectItem value="fail_closed">{t('accountRouting.failoverClosed')}</SelectItem>
                  </SelectContent>
                </Select>
                <span className="block text-[10px] leading-4 text-muted-foreground">{t('accountRouting.failoverHint')}</span>
              </label>
            </div>
          </div>

          <div className="rounded-[20px] bg-muted p-4">
            <div className="mb-2 flex items-center gap-2 text-sm font-medium">
              <HeartPulse className="h-4 w-4" />
              {t('accountRouting.tierSummaryTitle')}
            </div>
            <div className="space-y-1.5 text-[11px] text-muted-foreground">
              {tiers.map((tier) => (
                <div key={tier.priority} className="flex items-center justify-between gap-2">
                  <span>
                    {tier.priority === 0
                      ? t('accountRouting.tierPrimary')
                      : tier.priority === -20
                        ? t('accountRouting.tierBackup', {index: '1'})
                        : tier.priority === -30
                          ? t('accountRouting.tierBackup', {index: '2'})
                          : t('accountRouting.tierCustom', {priority: String(tier.priority)})} ({tier.priority})
                  </span>
                  <span className="tabular-nums">
                    {tier.members.filter((m) => m.enabled).length}/{tier.members.length}
                  </span>
                </div>
              ))}
            </div>
            <p className="mt-3 text-[10px] leading-4 text-muted-foreground">{t('accountRouting.reloadHint')}</p>
          </div>
        </aside>
      </div>

      {dirty && (
        <div className="sticky bottom-4 z-20 mx-auto flex w-full max-w-xl flex-wrap items-center gap-2 rounded-2xl border border-border/70 bg-background/95 px-3 py-2 shadow-lg backdrop-blur">
          <span className="text-xs font-medium">{t('accountRouting.dirty', {count: String(changes.length + (policyChanged ? 1 : 0))})}</span>
          <div className="ml-auto flex items-center gap-2">
            <Button variant="ghost" size="sm" className="h-8 rounded-full" disabled={saving} onClick={discard}>
              {t('accountRouting.discard')}
            </Button>
            <Button size="sm" className="h-8 rounded-full" disabled={saving} onClick={() => void save()}>
              {saving ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <Save className="mr-1.5 h-3.5 w-3.5" />}
              {t('accountRouting.save')}
            </Button>
          </div>
        </div>
      )}

      {weightFor && (
        <Dialog open onOpenChange={(open) => { if (!open) setWeightFor(null); }}>
          <DialogContent className="max-w-sm grid-cols-[minmax(0,1fr)]">
            <DialogHeader>
              <DialogTitle>{t('accountRouting.weightTitle')}</DialogTitle>
              <DialogDescription>{t('accountRouting.weightHint')}</DialogDescription>
            </DialogHeader>
            <DialogBody>
              <div className="px-6 pb-4">
                <Input className="h-10 rounded-xl bg-background text-sm tabular-nums" inputMode="decimal"
                       aria-label={t('accountRouting.weightTitle')}
                       value={weightValue} onChange={(e) => setWeightValue(e.target.value)}
                       onKeyDown={(e) => { if (e.key === 'Enter') applyWeight(); }} />
              </div>
            </DialogBody>
            <DialogFooter>
              <Button variant="outline" className="rounded-full" onClick={() => setWeightFor(null)}>{t('common.cancel')}</Button>
              <Button className="rounded-full" onClick={applyWeight}>{t('common.confirm')}</Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      )}

      {priorityFor && (
        <Dialog open onOpenChange={(open) => { if (!open) setPriorityFor(null); }}>
          <DialogContent className="max-w-sm grid-cols-[minmax(0,1fr)]">
            <DialogHeader>
              <DialogTitle>{t('accountRouting.priorityTitle')}</DialogTitle>
              <DialogDescription>{t('accountRouting.priorityHint')}</DialogDescription>
            </DialogHeader>
            <DialogBody>
              <div className="px-6 pb-4">
                <Input className="h-10 rounded-xl bg-background text-sm tabular-nums" inputMode="numeric"
                       aria-label={t('accountRouting.priorityTitle')}
                       value={priorityValue} onChange={(e) => setPriorityValue(e.target.value)}
                       onKeyDown={(e) => { if (e.key === 'Enter') applyPriority(); }} />
              </div>
            </DialogBody>
            <DialogFooter>
              <Button variant="outline" className="rounded-full" onClick={() => setPriorityFor(null)}>{t('common.cancel')}</Button>
              <Button className="rounded-full" onClick={applyPriority}>{t('common.confirm')}</Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      )}

      <AlertDialog open={refreshConfirmOpen} onOpenChange={setRefreshConfirmOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('accountRouting.unsavedSwitchTitle')}</AlertDialogTitle>
            <AlertDialogDescription>{t('accountRouting.unsavedSwitchDesc')}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
            <AlertDialogAction className="bg-destructive text-white hover:bg-destructive/90"
                               onClick={(event) => { event.preventDefault(); setRefreshConfirmOpen(false); void load(); }}>
              {t('accountRouting.unsavedSwitchConfirm')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
