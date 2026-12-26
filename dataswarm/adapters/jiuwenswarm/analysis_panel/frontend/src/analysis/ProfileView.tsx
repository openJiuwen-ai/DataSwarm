// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import type { FieldContext } from './types';
import type { ReactNode } from 'react';

export function ProfileView({
  context,
  renderValue = (value) => value,
}: {
  context?: FieldContext;
  renderValue?: (value: string | number, key: string) => ReactNode;
}) {
  if (!context) return <p className="sb-empty">尚未记录数据画像。</p>;
  const profile = context.profile ?? {};
  const protectedField = context.status === 'protected';
  const missing = context.status !== 'observed';
  const values = context.observed_values ?? [];
  const counts = values.map((value) => ({
    label: String(value.value ?? value.value_text ?? value.name ?? '未命名'),
    count: typeof value.count === 'number' ? value.count : typeof value.frequency === 'number' ? value.frequency : null,
  }));
  const max = Math.max(1, ...counts.map((value) => value.count ?? 0));
  const numericLabels: Record<string, string> = {
    min: '最小值',
    max: '最大值',
    mean: '平均值',
    median: '中位数',
    std: '标准差',
    min_value: '最小值',
    max_value: '最大值',
    avg: '平均值',
    non_null_rows: '有效观测数',
    min_date: '最早观测日期',
    max_date: '最晚观测日期',
    min_time: '最早观测时间',
    max_time: '最晚观测时间',
    p25: '下四分位数',
    p75: '上四分位数',
  };
  return (
    <div className="sb-profile">
      {missing ? (
        <div className="sb-scope">
          <strong>
            {protectedField ? '内容受保护' : profile.collection_status === 'failed' ? '画像采集未成功' : '尚无可用观测'}
          </strong>
          <p>{protectedField ? '不展示原始值、样本与数值范围。' : '没有记录的统计不按零值呈现。'}</p>
        </div>
      ) : (
        <>
          <div className="sb-stats">
            <div>
              <label>观测数量</label>
              <b>{renderValue(profile.sample_rows ?? '未记录', 'sample_rows')}</b>
              <small>{profile.complete ? '全量统计' : '有限观测'}</small>
            </div>
            <div>
              <label>观测缺失率</label>
              <b>
                {renderValue(
                  profile.null_ratio == null ? '未记录' : `${(profile.null_ratio * 100).toFixed(1)}%`,
                  'null_ratio',
                )}
              </b>
              <small>当前采集范围内</small>
            </div>
            <div>
              <label>不同值数量</label>
              <b>{renderValue(profile.distinct_count ?? '未记录', 'distinct_count')}</b>
              <small>当前采集范围内</small>
            </div>
          </div>
          {counts.length > 0 && (
            <section className="sb-card">
              <h3>已观察到的取值</h3>
              <p className="sb-muted">有限取值列表不代表完整分布。</p>
              {counts.map((value, index) => (
                <div className="sb-dist" key={`${value.label}-${index}`}>
                  <span title={value.label}>{renderValue(value.label, `value:${index}:label`)}</span>
                  {value.count !== null && (
                    <>
                      <div>
                        <i style={{ width: `${(value.count / max) * 100}%` }} />
                      </div>
                      <b>{renderValue(value.count, `value:${index}:count`)}</b>
                    </>
                  )}
                </div>
              ))}
            </section>
          )}
          {profile.numeric_profile &&
            Object.values(profile.numeric_profile).some((value) => ['string', 'number'].includes(typeof value)) && (
              <section className="sb-card">
                <h3>数值与范围</h3>
                {Object.entries(profile.numeric_profile)
                  .filter(([, value]) => ['string', 'number'].includes(typeof value))
                  .map(([key, value]) => (
                    <div className="sb-kv" key={key}>
                      <span>{numericLabels[key] ?? key}</span>
                      <span>{renderValue(String(value), `numeric:${key}`)}</span>
                    </div>
                  ))}
              </section>
            )}
        </>
      )}
      <div className="sb-scope">
        <strong>来源与统计边界</strong>
        <p>
          采集范围：
          {profile.population_scope === 'full'
            ? '全量'
            : profile.population_scope === 'sample'
              ? '抽样'
              : profile.population_scope === 'bounded_sample'
                ? '有限采样'
                : profile.population_scope === 'unknown'
                  ? '未记录'
                  : profile.population_scope || '未记录'}{' '}
          · {profile.complete ? '已完整采集' : '不作全量完整性承诺'}
        </p>
        <p>观测时间：{profile.observed_at || '未记录'}</p>
        <p>仅呈现已保存的观测，不发起新采样，不替代当前问题的查询结果。</p>
      </div>
    </div>
  );
}
