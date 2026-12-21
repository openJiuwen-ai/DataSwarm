// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/** 业务知识页导航帮手：URL 尾段决定子 tab（/documents 文档管理、/review 知识管理）。 */
export function navigateToKnowledgeReview(): void {
  window.history.pushState(null, '', '/dataagent/knowledge/review');
  window.dispatchEvent(new Event('jiuwen:nav-business-knowledge'));
  window.dispatchEvent(new Event('jiuwen:routechange'));
}
