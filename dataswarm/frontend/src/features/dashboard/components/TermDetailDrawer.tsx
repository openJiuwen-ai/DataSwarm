// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/** 术语详情抽屉（glossary P0）：定义全文 / 别名 / 元信息 / 投影同步状态，只读。 */

import { useEffect, useState } from 'react';
import { Badge } from '../../_shared/ui';
import { glossaryApi } from '../api/glossaryApi';
import type { TermDef } from '../types/dashboard';
import { X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

interface TermDetailDrawerProps {
  term: TermDef;
  onClose: () => void;
}

export function TermDetailDrawer({ term, onClose }: TermDetailDrawerProps) {
  const { t } = useTranslation();
  const [full, setFull] = useState<TermDef | null>(null);

  // 详情接口附带 vector_count（列表接口不带）
  useEffect(() => {
    glossaryApi.get(term.term_id).then(setFull).catch(() => setFull(null));
  }, [term.term_id]);

  const shown = full || term;
  const synonyms = shown.synonyms_list || [];
  const vectorCount = full?.vector_count;

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-black/40" onClick={onClose}>
      <div className="flex h-full w-full max-w-xl flex-col border-l border-border bg-bg shadow-2xl" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center justify-between border-b border-border px-5 py-3">
          <div className="flex items-center gap-2">
            <h3 className="flex items-center gap-2 text-base font-semibold text-text-strong">
              {shown.name}
              <Badge tone={shown.status === 'active' ? 'success' : shown.status === 'inactive' ? 'warn' : 'neutral'}>
                {t(`glossary.status.${shown.status}`)}
              </Badge>
            </h3>
          </div>
          <button className="rounded p-1 text-text-muted hover:bg-secondary" onClick={onClose}><X size={18} /></button>
        </div>

        <div className="flex-1 space-y-5 overflow-y-auto p-5">
          {shown.physical_associations_invalid && (
            <p className="rounded border border-warn p-3 text-xs text-warn">
              {t('glossary.detail.physicalAssociationsInvalid')}
            </p>
          )}
          {/* 定义 */}
          <section>
            <h4 className="mb-2 text-sm font-medium text-text-strong">{t('glossary.detail.definition')}</h4>
            <p className="whitespace-pre-wrap rounded bg-secondary p-3 text-sm text-text">{shown.definition || '—'}</p>
          </section>

          {/* 别名 */}
          <section>
            <h4 className="mb-2 text-sm font-medium text-text-strong">{t('glossary.detail.synonyms')}</h4>
            {synonyms.length === 0 && <p className="text-xs text-text-muted">{t('glossary.detail.noSynonyms')}</p>}
            <div className="flex flex-wrap gap-1">
              {synonyms.map((s) => (
                <span key={s} className="rounded-full bg-secondary px-2 py-0.5 text-xs">{s}</span>
              ))}
            </div>
          </section>

          {/* 元信息 */}
          <section>
            <h4 className="mb-2 text-sm font-medium text-text-strong">{t('glossary.detail.meta')}</h4>
            <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-xs">
              <div><dt className="text-text-muted">{t('glossary.detail.owner')}</dt><dd>{shown.owner || '—'}</dd></div>
              <div><dt className="text-text-muted">{t('glossary.detail.source')}</dt><dd>{shown.source || '—'}</dd></div>
              <div><dt className="text-text-muted">{t('glossary.detail.tags')}</dt><dd>{shown.tags || '—'}</dd></div>
              <div><dt className="text-text-muted">{t('glossary.detail.updatedAt')}</dt><dd>{shown.updated_at}</dd></div>
              <div className="col-span-2"><dt className="text-text-muted">{t('glossary.detail.termId')}</dt>
                <dd className="font-mono text-[11px]">{shown.term_id}</dd></div>
              <div className="col-span-2"><dt className="text-text-muted">{t('glossary.detail.fingerprint')}</dt>
                <dd className="font-mono text-[11px]">{shown.fingerprint ? `${shown.fingerprint.slice(0, 16)}…` : '—'}</dd></div>
            </dl>
          </section>

          {/* 投影同步状态 */}
          <section>
            <h4 className="mb-2 text-sm font-medium text-text-strong">{t('glossary.detail.projection')}</h4>
            <p className="text-xs text-text-muted">
              {vectorCount == null
                ? t('glossary.detail.projectionLoading')
                : t('glossary.detail.vectorCount', { count: vectorCount })}
            </p>
            <p className="mt-1 text-xs text-text-muted">{t('glossary.detail.projectionHint')}</p>
          </section>
        </div>
      </div>
    </div>
  );
}
