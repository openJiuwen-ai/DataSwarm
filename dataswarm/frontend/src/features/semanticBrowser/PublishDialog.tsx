// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/**
 * 发布对话框：干跑校验（`working-copy:validate`，无副作用）→ 展示发布口径计数与口径声明、
 * issues 文字列表 → 确认后幂等发布（`releases:publish`）。发布入口全产品唯一在本体工作台
 * 工具栏；Release 页只浏览（Q10 拍板）。未保存的建模修改（dirty）由工具栏禁用发布按钮。
 */
import { useEffect, useState } from 'react';
import { X } from 'lucide-react';
import { publishRelease, validateWorkingCopy, type ReleaseRow, type ValidateResult } from '../release/api';
import { groupedCounts } from '../release/releaseModel';
import type { WorkbenchData } from './workbenchApi';
import '../release/release.css';

export function PublishDialog({
  workspace,
  data,
  onClose,
  onPublished,
}: {
  workspace: string;
  data: WorkbenchData;
  onClose: () => void;
  onPublished: (release: ReleaseRow) => void;
}) {
  const [result, setResult] = useState<ValidateResult | null>(null);
  const [error, setError] = useState('');
  const [phase, setPhase] = useState<'validating' | 'ready' | 'publishing'>('validating');

  useEffect(() => {
    let mounted = true;
    void validateWorkingCopy(workspace)
      .then((check) => {
        if (mounted) {
          setResult(check);
          setPhase('ready');
        }
      })
      .catch((reason: Error) => {
        if (mounted) {
          setError(reason.message);
          setPhase('ready');
        }
      });
    return () => {
      mounted = false;
    };
  }, [workspace]);

  const publish = async () => {
    setPhase('publishing');
    setError('');
    try {
      const release = await publishRelease(workspace);
      onPublished(release);
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : String(reason));
      setPhase('ready');
    }
  };

  return (
    <div className="ow-overlay">
      <section className="ow-dialog" role="dialog" aria-modal="true" aria-label="发布新版本">
        <header>
          <h2>发布新版本</h2>
          <button onClick={onClose} aria-label="关闭发布">
            <X size={17} />
          </button>
        </header>
        <div className="ow-dialog-body">
          {phase === 'validating' && <p className="ow-muted">正在干跑发布校验…</p>}
          {result && (
            <>
              <h3>发布口径预览</h3>
              <div className="rl-chips">
                {groupedCounts(data).map((entry) => (
                  <span key={entry.group} className={`rl-chip rl-chip-${entry.group}`}>
                    <i className="rl-chip-dot" />
                    <span>{entry.label}</span>
                    <strong>{entry.count}</strong>
                  </span>
                ))}
              </div>
              <p className="rl-publish-note">
                口径声明：只含已发布口径；待完善（候选/待审核）徽标节点不进入本版本。
                相同内容重复发布幂等返回既有版本。
              </p>
              {result.issues.length > 0 && (
                <section className="ow-card">
                  <h3>{result.ok ? '提示' : '校验未通过'}</h3>
                  {result.issues.map((issue, index) => (
                    <p key={index}>· {issue}</p>
                  ))}
                  {!result.ok && <p className="rl-card-error">需先处理以上问题再发布。</p>}
                </section>
              )}
            </>
          )}
          {error && (
            <p className="rl-card-error" role="alert">
              {error}
            </p>
          )}
          <div className="rl-publish-actions">
            <button onClick={onClose} disabled={phase === 'publishing'}>
              取消
            </button>
            <button
              className="ow-primary"
              disabled={phase !== 'ready' || !result?.ok}
              onClick={() => void publish()}
            >
              {phase === 'publishing' ? '正在发布…' : '确认发布'}
            </button>
          </div>
        </div>
      </section>
    </div>
  );
}