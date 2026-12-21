// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/**
 * 知识派生全局公告框状态。
 *
 * 数据源绑定/换库会触发后台知识派生任务（L1 schema 正则 + L2 LLM 深化），
 * 用户此刻往往已经离开数据源页——由触发点 open()，App 级公告框轮询任务
 * 状态并展示「正在进行/已完成/失败」，用户可随时关闭。
 */
import { create } from 'zustand';

interface KnowledgeDerivationNoticeState {
  visible: boolean;
  workspaceId: string | null;
  sourceId: string | null;
  open: (workspaceId: string, sourceId: string) => void;
  close: () => void;
}

export const useKnowledgeDerivationNotice = create<KnowledgeDerivationNoticeState>((set) => ({
  visible: false,
  workspaceId: null,
  sourceId: null,
  open: (workspaceId, sourceId) => set({ visible: true, workspaceId, sourceId }),
  close: () => set({ visible: false, workspaceId: null, sourceId: null }),
}));
