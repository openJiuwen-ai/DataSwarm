// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/** 术语新建/编辑抽屉（glossary P0：name + definition + 别名/owner/tags；新建支持消歧开关）。 */

import { useRef, useState } from 'react';
import { useDashboardStore } from '../store/dashboardStore';
import { Button, Field, inputClass } from '../../_shared/ui';
import type { TermDef } from '../types/dashboard';
import type {
  CreateTermOutcome,
  DisambiguationMode,
  DisambiguationWarning,
} from '../api/glossaryDisambiguation';
import { AlertTriangle, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

type ConflictOutcome = Extract<CreateTermOutcome, { kind: 'conflict' }>;
type UnavailableOutcome = Extract<CreateTermOutcome, { kind: 'semantic_unavailable' }>;

interface TermFormDrawerProps {
  term: TermDef | null;
  onClose: () => void;
  onSaved: () => void;
}

/** 疑似重复术语条目：冲突面板与 success warning banner 共用。 */
function DisambiguationEntry({ item }: { item: DisambiguationWarning }) {
  const { t } = useTranslation();
  const details: string[] = [];
  if (item.qualified_name) details.push(`${t('glossary.form.disambiguation.fields.qualifiedName')}: ${item.qualified_name}`);
  if (item.tier) details.push(`${t('glossary.form.disambiguation.fields.tier')}: ${item.tier}`);
  if (item.relation) details.push(`${t('glossary.form.disambiguation.fields.relation')}: ${item.relation}`);
  if (item.confidence !== undefined) {
    details.push(`${t('glossary.form.disambiguation.fields.confidence')}: ${item.confidence.toFixed(2)}`);
  }
  return (
    <li className="rounded border border-border bg-card px-2.5 py-2 text-xs">
      <div className="font-medium text-text">{item.name || item.term_id}</div>
      {item.definition && <div className="mt-0.5 text-text-muted">{item.definition}</div>}
      {details.length > 0 && <div className="mt-0.5 text-text-tertiary">{details.join(' · ')}</div>}
      {item.reason && (
        <div className="mt-0.5 text-text-tertiary">
          {t('glossary.form.disambiguation.fields.reason')}: {item.reason}
        </div>
      )}
    </li>
  );
}

export function TermFormDrawer({ term, onClose, onSaved }: TermFormDrawerProps) {
  const { t } = useTranslation();
  const store = useDashboardStore();
  const isEdit = !!term;

  const [name, setName] = useState(term?.name || '');
  const [definition, setDefinition] = useState(term?.definition || '');
  const [synonyms, setSynonyms] = useState(term?.synonyms_list?.join(', ') || '');
  const [owner, setOwner] = useState(term?.owner || '');
  const [tags, setTags] = useState(term?.tags || '');
  const [mode, setMode] = useState<DisambiguationMode>('manual');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [conflict, setConflict] = useState<ConflictOutcome | null>(null);
  const [unavailable, setUnavailable] = useState<UnavailableOutcome | null>(null);
  const [warnings, setWarnings] = useState<DisambiguationWarning[]>([]);
  const savingRef = useRef(false);
  const nameInputRef = useRef<HTMLInputElement>(null);

  const createdWithWarnings = warnings.length > 0;

  const handleSave = async () => {
    // saving 状态渲染是异步的，用 ref 兜住快速双击 / 回车重复提交
    if (savingRef.current) return;
    setError('');
    setConflict(null);
    setUnavailable(null);
    setWarnings([]);
    if (!name.trim()) { setError(t('glossary.form.errors.nameRequired')); return; }
    if (!definition.trim()) { setError(t('glossary.form.errors.definitionRequired')); return; }
    savingRef.current = true;
    setSaving(true);
    try {
      const input = {
        name: name.trim(),
        definition: definition.trim(),
        synonyms: synonyms.trim() || undefined,
        owner: owner.trim() || undefined,
        tags: tags.trim() || undefined,
      };
      if (isEdit && term) {
        const saved = await store.updateTerm(term.term_id, input);
        if (saved) {
          onSaved();
        } else {
          // store 里的 error 是闭包旧值，取实时快照
          setError(useDashboardStore.getState().error || t('glossary.form.errors.saveFailed'));
        }
        return;
      }

      const outcome = await store.createTerm(input, { disambiguationMode: mode });
      switch (outcome.kind) {
        case 'created':
          if (outcome.disambiguation && outcome.disambiguation.warnings.length > 0) {
            // 非阻塞：术语已入库，保留抽屉展示疑似重复清单，由「完成」关闭
            setWarnings(outcome.disambiguation.warnings);
          } else {
            onSaved();
          }
          break;
        case 'conflict':
          setConflict(outcome);
          break;
        case 'semantic_unavailable':
          setUnavailable(outcome);
          break;
        case 'invalid': {
          const detail = outcome.detail || outcome.error;
          const looksDuplicate = /exist|duplicat|unique|conflict|重复|已存在|唯一|冲突/i.test(detail);
          setError(looksDuplicate
            ? t('glossary.form.errors.exactConflict', { detail })
            : t('glossary.form.errors.invalid', { detail }));
          break;
        }
        case 'error':
          if (outcome.aborted) setError(t('glossary.form.errors.timeout'));
          else if (outcome.message === 'workspace_changed') setError(t('glossary.form.errors.workspaceChanged'));
          else setError(outcome.message || t('glossary.form.errors.saveFailed'));
          break;
      }
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  };

  const switchToManual = () => {
    setMode('manual');
    setConflict(null);
    setUnavailable(null);
    setError('');
  };

  const editAndRetry = () => {
    setConflict(null);
    setError('');
    nameInputRef.current?.focus();
    nameInputRef.current?.select();
  };

  const unavailableHintKey = unavailable?.reason === 'embedding'
    ? 'glossary.form.disambiguation.unavailableEmbedding'
    : unavailable?.reason === 'llm'
      ? 'glossary.form.disambiguation.unavailableLlm'
      : 'glossary.form.disambiguation.unavailableGeneric';

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-black/40" onClick={onClose}>
      <div className="flex h-full w-full max-w-xl flex-col border-l border-border bg-bg shadow-2xl" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center justify-between border-b border-border px-5 py-3">
          <h3 className="text-base font-semibold text-text-strong">{t(isEdit ? 'glossary.form.editTitle' : 'glossary.form.createTitle')}</h3>
          <button className="rounded p-1 text-text-muted hover:bg-secondary" onClick={onClose}><X size={18} /></button>
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto p-5">
          <Field label={t('glossary.form.name')}>
            <input ref={nameInputRef} className={inputClass} value={name} onChange={(e) => setName(e.target.value)} placeholder={t('glossary.form.namePlaceholder')} />
          </Field>

          <Field label={t('glossary.form.definition')}>
            <textarea className={`${inputClass} h-32`} value={definition} onChange={(e) => setDefinition(e.target.value)} placeholder={t('glossary.form.definitionPlaceholder')} />
          </Field>

          <Field label={t('glossary.form.synonyms')}>
            <input className={inputClass} value={synonyms} onChange={(e) => setSynonyms(e.target.value)} placeholder={t('glossary.form.synonymsPlaceholder')} />
            <span className="mt-1 block text-xs text-text-muted">{t('glossary.form.synonymsHint')}</span>
          </Field>

          <Field label={t('glossary.form.owner')}>
            <input className={inputClass} value={owner} onChange={(e) => setOwner(e.target.value)} placeholder={t('glossary.form.ownerPlaceholder')} />
          </Field>

          <Field label={t('glossary.form.tags')}>
            <input className={inputClass} value={tags} onChange={(e) => setTags(e.target.value)} placeholder={t('glossary.form.tagsPlaceholder')} />
          </Field>

          {isEdit ? (
            <p className="text-xs text-text-muted">{t('glossary.form.disambiguation.editHint')}</p>
          ) : (
            <div>
              <span className="mb-1 block text-xs text-text-muted">{t('glossary.form.disambiguation.label')}</span>
              <div className="space-y-2">
                <label className="flex cursor-pointer items-start gap-2 text-sm">
                  <input
                    type="radio"
                    className="mt-1"
                    name="glossary-disambiguation-mode"
                    checked={mode === 'manual'}
                    disabled={saving || createdWithWarnings}
                    onChange={() => { setMode('manual'); setConflict(null); setUnavailable(null); setError(''); }}
                  />
                  <span>
                    <span className="font-medium text-text">{t('glossary.form.disambiguation.manual')}</span>
                    <span className="mt-0.5 block text-xs text-text-muted">{t('glossary.form.disambiguation.manualHint')}</span>
                  </span>
                </label>
                <label className="flex cursor-pointer items-start gap-2 text-sm">
                  <input
                    type="radio"
                    className="mt-1"
                    name="glossary-disambiguation-mode"
                    checked={mode === 'auto'}
                    disabled={saving || createdWithWarnings}
                    onChange={() => { setMode('auto'); setConflict(null); setUnavailable(null); setError(''); }}
                  />
                  <span>
                    <span className="font-medium text-text">{t('glossary.form.disambiguation.auto')}</span>
                    <span className="mt-0.5 block text-xs text-text-muted">{t('glossary.form.disambiguation.autoHint')}</span>
                  </span>
                </label>
              </div>
            </div>
          )}

          {conflict && (
            <div className="space-y-2 rounded-lg border border-warn bg-warn-subtle px-3 py-2.5">
              <p className="flex items-center gap-1.5 text-xs font-medium text-warn">
                <AlertTriangle size={13} className="shrink-0" />
                {t('glossary.form.disambiguation.conflictTitle')}
              </p>
              <p className="text-xs text-text">{t('glossary.form.disambiguation.conflictHint')}</p>
              {conflict.detail && <p className="text-xs text-text-muted">{conflict.detail}</p>}
              {conflict.suggestions.length > 0 && (
                <ul className="space-y-1.5">
                  {conflict.suggestions.map((item, index) => (
                    <DisambiguationEntry key={`${item.term_id || 'suggestion'}-${index}`} item={item} />
                  ))}
                </ul>
              )}
              <div className="flex flex-wrap gap-2 pt-1">
                <Button onClick={editAndRetry}>{t('glossary.form.disambiguation.editRetry')}</Button>
                <Button onClick={switchToManual}>{t('glossary.form.disambiguation.switchManual')}</Button>
              </div>
            </div>
          )}

          {unavailable && (
            <div className="space-y-2 rounded-lg border border-warn bg-warn-subtle px-3 py-2.5">
              <p className="flex items-center gap-1.5 text-xs font-medium text-warn">
                <AlertTriangle size={13} className="shrink-0" />
                {t('glossary.form.disambiguation.unavailableTitle')}
              </p>
              <p className="text-xs text-text">{t(unavailableHintKey)}</p>
              {unavailable.detail && <p className="text-xs text-text-muted">{unavailable.detail}</p>}
              <div className="flex flex-wrap gap-2 pt-1">
                <Button onClick={switchToManual}>{t('glossary.form.disambiguation.switchManual')}</Button>
              </div>
            </div>
          )}

          {createdWithWarnings && (
            <div className="space-y-2 rounded-lg border border-warn bg-warn-subtle px-3 py-2.5">
              <p className="flex items-center gap-1.5 text-xs font-medium text-warn">
                <AlertTriangle size={13} className="shrink-0" />
                {t('glossary.form.disambiguation.warningsTitle', { count: warnings.length })}
              </p>
              <p className="text-xs text-text">{t('glossary.form.disambiguation.warningsHint')}</p>
              <ul className="space-y-1.5">
                {warnings.map((item, index) => (
                  <DisambiguationEntry key={`${item.term_id || 'warning'}-${index}`} item={item} />
                ))}
              </ul>
            </div>
          )}
        </div>

        {error && <span className="px-5 text-xs text-danger">{error}</span>}
        {!isEdit && mode === 'auto' && saving && (
          <span className="px-5 text-xs text-text-muted">{t('glossary.form.disambiguation.checking')}</span>
        )}

        <div className="flex items-center justify-end gap-2 border-t border-border px-5 py-3">
          <Button variant="ghost" onClick={onClose}>{t('common.cancel')}</Button>
          <Button
            variant="primary"
            loading={saving}
            disabled={saving}
            onClick={createdWithWarnings ? onSaved : () => void handleSave()}
          >
            {createdWithWarnings
              ? t('glossary.form.disambiguation.done')
              : t(isEdit ? 'common.save' : 'glossary.form.create')}
          </Button>
        </div>
      </div>
    </div>
  );
}
