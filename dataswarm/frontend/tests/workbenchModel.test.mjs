// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// 本体工作台纯逻辑单测：深链 focus 的初始选中解析（历史版本跳转已删知识不静默换条目）。
import test from 'node:test';
import assert from 'node:assert/strict';
import { resolveInitialSelection } from '../src/features/semanticBrowser/workbenchModel.ts';

test('resolveInitialSelection 深链 focus 命中列表时定位该条目', () => {
  assert.deepEqual(resolveInitialSelection(['term:a', 'term:b'], 'term:b'), { selected: 'term:b', missingFocus: '' });
});

test('resolveInitialSelection 深链指向草稿已删除的知识时置空并标记缺失，不回落第一项', () => {
  assert.deepEqual(resolveInitialSelection(['term:a', 'term:b'], 'term:gone'), {
    selected: '',
    missingFocus: 'term:gone',
  });
  assert.deepEqual(resolveInitialSelection([], 'term:gone'), { selected: '', missingFocus: 'term:gone' });
});

test('resolveInitialSelection 无深链 focus 时保持选中第一项的既有惯例', () => {
  assert.deepEqual(resolveInitialSelection(['term:a', 'term:b'], ''), { selected: 'term:a', missingFocus: '' });
  assert.deepEqual(resolveInitialSelection([], ''), { selected: '', missingFocus: '' });
});
