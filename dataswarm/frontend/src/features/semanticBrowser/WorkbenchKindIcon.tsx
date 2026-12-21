// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { BookOpen, Box, ChartNoAxesCombined, FileText, GitCompareArrows, Settings2 } from 'lucide-react';

const icons = {
  entity: Box,
  term: BookOpen,
  metric: ChartNoAxesCombined,
  rule: Settings2,
  mapping: GitCompareArrows,
  example: FileText,
};

export function WorkbenchKindIcon({ kind }: { kind: string }) {
  const Icon = icons[kind as keyof typeof icons] || FileText;
  return (
    <span className={`ow-kind-icon ow-kind-${kind}`} aria-hidden="true">
      <Icon size={17} />
    </span>
  );
}
