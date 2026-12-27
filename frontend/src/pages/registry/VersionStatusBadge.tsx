/** The pill that says where a module version's publishing stands. */

import { Badge } from '@webbpulse/ui';

import type { ModuleVersionStatus } from '../../api';
import { STATUS_LABELS, STATUS_VARIANTS } from './moduleText';

/**
 * A tone-soft pill for one version status.
 *
 * @returns A tone-soft pill for one version status.
 */
export function VersionStatusBadge({
  status,
}: {
  status: ModuleVersionStatus;
}): React.ReactElement {
  return (
    <Badge
      variant={STATUS_VARIANTS[status]}
      data-testid="version-status"
      data-status={status}
    >
      {STATUS_LABELS[status]}
    </Badge>
  );
}
