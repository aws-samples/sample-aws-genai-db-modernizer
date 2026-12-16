// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

import { forwardRef } from 'react';
import { useTranslation } from 'react-i18next';
import Checkbox from '@cloudscape-design/components/checkbox';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import { ENGINE_LABELS } from '../utils/engineCatalog.generated';
import { PREVIEW_TARGET_ENGINES, SELECTABLE_TARGET_ENGINES } from '../utils/targetEngines';

/**
 * The target-engine checkboxes, one per active engine of the catalog (#724). A future
 * placeholder is not offered (#2327: no "Coming soon" boxes); a preview engine is
 * offered unticked and labelled "Preview" (#1582), because it is routed only when the
 * customer ticks it. Each carries the locale
 * description `create-analysis.target-databases.<engine id>-description`. The ref
 * focuses the first checkbox, for a form that moves focus to its first invalid field.
 */
const TargetEngineCheckboxes = forwardRef(function TargetEngineCheckboxes({ selection, onChange, disabled }, ref) {
  const { t } = useTranslation();
  const label = (id) => (PREVIEW_TARGET_ENGINES.includes(id)
    ? t('create-analysis.target-databases.preview', { engine: ENGINE_LABELS[id] })
    : ENGINE_LABELS[id]);
  return (
    <ColumnLayout columns={2}>
      {SELECTABLE_TARGET_ENGINES.map((id, index) => (
        <Checkbox
          key={id}
          ref={index === 0 ? ref : undefined}
          checked={selection?.[id] === true}
          disabled={disabled}
          onChange={({ detail }) => onChange(id, detail.checked)}
          description={t(`create-analysis.target-databases.${id}-description`)}
        >
          {label(id)}
        </Checkbox>
      ))}
    </ColumnLayout>
  );
});

export default TargetEngineCheckboxes;
