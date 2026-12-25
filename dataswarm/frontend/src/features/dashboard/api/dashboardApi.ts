// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/** BI看板 REST API 层。 */

import type {
  DimensionDef,
  DashboardDef,
  CardDef,
  RenderedCard,
  RenderedDashboard,
  DimensionInput,
  DashboardInput,
  CardInput,
  DashboardFilters,
} from '../types/dashboard';
import { engineRequest, fetchAllPages, pickDeclared } from '../../../utils/engineApi';

const DIMENSIONS = '/v1/workspaces/{workspace_id}/dimensions';
const DIMENSION = `${DIMENSIONS}/{dimension_id}`;
const DASHBOARDS = '/v1/workspaces/{workspace_id}/dashboards';
const DASHBOARD = `${DASHBOARDS}/{dashboard_id}`;
const CARDS = `${DASHBOARD}/cards`;
const CARD = `${CARDS}/{card_id}`;
/** 列表接口每页的上限；看板、维度和卡片都是一个小集合，一次取完 */
const PAGE_SIZE = 1000;

export const dashboardApi = {
  // ---- 维度 ----
  listDimensions: async (): Promise<{ dimensions: DimensionDef[] }> => {
    const { items } = await fetchAllPages<DimensionDef>(DIMENSIONS, { pageSize: PAGE_SIZE });
    return { dimensions: items };
  },
  getDimension: (id: string) => engineRequest<DimensionDef>(DIMENSION, { path: { dimension_id: id } }),
  createDimension: (input: DimensionInput) =>
    engineRequest<DimensionDef>(DIMENSIONS, { method: 'POST', body: input }),
  updateDimension: (id: string, input: DimensionInput) =>
    engineRequest<DimensionDef>(DIMENSION, { method: 'PATCH', path: { dimension_id: id }, body: input }),
  /** 删除成功即 ok；维度不存在时服务端回答 404，这里抛错 */
  deleteDimension: async (id: string): Promise<{ ok: boolean }> => {
    await engineRequest(`${DIMENSION}`, { method: 'DELETE', path: { dimension_id: id } });
    return { ok: true };
  },
  getDimensionValues: (id: string) =>
    engineRequest<{ values: unknown[] }>(`${DIMENSION}/values`, { path: { dimension_id: id } }),

  // ---- 看板 ----
  listDashboards: async (status?: string, owner?: string): Promise<{ dashboards: DashboardDef[] }> => {
    const { items } = await fetchAllPages<DashboardDef>(DASHBOARDS, {
      pageSize: PAGE_SIZE,
      query: pickDeclared({ status, owner }, ['status', 'owner']),
    });
    return { dashboards: items };
  },
  getDashboard: (id: string) => engineRequest<DashboardDef>(DASHBOARD, { path: { dashboard_id: id } }),
  createDashboard: (input: DashboardInput) =>
    engineRequest<DashboardDef>(DASHBOARDS, { method: 'POST', body: input }),
  updateDashboard: (id: string, input: DashboardInput) =>
    engineRequest<DashboardDef>(DASHBOARD, { method: 'PATCH', path: { dashboard_id: id }, body: input }),
  deleteDashboard: async (id: string): Promise<{ ok: boolean }> => {
    await engineRequest(DASHBOARD, { method: 'DELETE', path: { dashboard_id: id } });
    return { ok: true };
  },
  renderDashboard: (id: string, forceRefresh?: boolean, filters?: DashboardFilters) =>
    engineRequest<RenderedDashboard>(`${DASHBOARD}:render`, {
      method: 'POST',
      path: { dashboard_id: id },
      body: {
        force_refresh: forceRefresh ?? false,
        time_range: filters?.time_range,
        dimensions: filters?.dimensions,
      },
    }),

  // ---- 看板卡片（卡片从属于看板，地址里两个编号都要带）----
  listCards: async (dashboardId: string): Promise<{ cards: CardDef[] }> => {
    const data = await engineRequest<{ cards: CardDef[] }>(CARDS, { path: { dashboard_id: dashboardId } });
    return { cards: data.cards ?? [] };
  },
  createCard: (dashboardId: string, input: CardInput) =>
    engineRequest<CardDef>(CARDS, { method: 'POST', path: { dashboard_id: dashboardId }, body: input }),
  updateCard: (dashboardId: string, cardId: string, input: CardInput) =>
    engineRequest<CardDef>(CARD, { method: 'PATCH', path: { dashboard_id: dashboardId, card_id: cardId }, body: input }),
  deleteCard: async (dashboardId: string, cardId: string): Promise<{ ok: boolean }> => {
    await engineRequest(CARD, { method: 'DELETE', path: { dashboard_id: dashboardId, card_id: cardId } });
    return { ok: true };
  },
  reorderCards: async (dashboardId: string, cardIds: string[]): Promise<{ ok: boolean }> => {
    await engineRequest(`${DASHBOARD}/cards:reorder`, {
      method: 'POST', path: { dashboard_id: dashboardId }, body: { card_ids: cardIds },
    });
    return { ok: true };
  },
  renderCard: (dashboardId: string, cardId: string, forceRefresh?: boolean) =>
    engineRequest<RenderedCard>(`${CARD}:render`, {
      method: 'POST',
      path: { dashboard_id: dashboardId, card_id: cardId },
      body: { force_refresh: forceRefresh ?? false },
    }),

  // ---- 从 dw-report 导入 ----
  importFromReport: (specPath: string, dashboardName?: string, sourceId?: string) =>
    engineRequest<DashboardDef>(`${DASHBOARDS}:import-from-report`, {
      method: 'POST',
      body: { spec_path: specPath, dashboard_name: dashboardName, source_id: sourceId },
    }),
};
