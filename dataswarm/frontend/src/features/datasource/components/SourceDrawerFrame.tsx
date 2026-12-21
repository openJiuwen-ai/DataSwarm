// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useEffect, useRef, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, X } from 'lucide-react';

export function SourceDrawerFrame({
  title,
  step,
  onClose,
  children,
  footer,
  busy = false,
}: {
  title: string;
  step?: 1 | 2;
  onClose: () => void;
  children: ReactNode;
  footer: ReactNode;
  busy?: boolean;
}) {
  const { t } = useTranslation();
  const dialog = useRef<HTMLElement>(null);
  const close = useRef(onClose);
  close.current = onClose;
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    dialog.current?.focus();
    const handleKey = (event: KeyboardEvent) => {
      if (document.querySelector('[role="alertdialog"]')) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        close.current();
      }
      if (event.key !== 'Tab') return;
      const nodes = Array.from(
        dialog.current?.querySelectorAll<HTMLElement>(
          'button:not(:disabled), input:not(:disabled), select:not(:disabled), [tabindex="0"]',
        ) ?? [],
      );
      const first = nodes[0];
      const last = nodes[nodes.length - 1];
      if (event.shiftKey && (document.activeElement === first || document.activeElement === dialog.current)) {
        event.preventDefault();
        last?.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first?.focus();
      }
    };
    document.addEventListener('keydown', handleKey);
    return () => {
      document.removeEventListener('keydown', handleKey);
      previous?.focus();
    };
  }, []);
  return (
    // 表单抽屉：点遮罩不关闭，防误触丢失已填信息；关闭走 X / 取消 / Esc（SourceFormDrawer 侧均有 dirty 确认）
    <div className="datasource-drawer-backdrop">
      <aside
        ref={dialog}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-label={title}
        className="datasource-drawer"
        onClick={(event) => event.stopPropagation()}
      >
        <header className="datasource-drawer-header">
          <div className="ds-drawer-title">
            <h2>{title}</h2>
            <button
              className="ds-icon-button"
              title={t('common.close')}
              aria-label={t('common.close')}
              disabled={busy}
              onClick={onClose}
            >
              <X size={20} />
            </button>
          </div>
          {step && (
            <ol className="ds-steps">
              {[1, 2].map((number) => (
                <li
                  key={number}
                  className={step === number ? 'is-active' : ''}
                  aria-current={step === number ? 'step' : undefined}
                >
                  <span className="ds-step-number">{number < step ? <Check size={16} /> : number}</span>
                  <span>{t(number === 1 ? 'dataSource.typeDialog.stepType' : 'dataSource.typeDialog.stepConfig')}</span>
                </li>
              ))}
            </ol>
          )}
        </header>
        <div className="datasource-drawer-body">{children}</div>
        <footer className="datasource-drawer-footer">{footer}</footer>
      </aside>
    </div>
  );
}
