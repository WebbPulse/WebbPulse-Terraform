/** The tag that marks a destroy run wherever runs are listed or shown. */

import { Badge } from '@webbpulse/ui';

/** Props for {@link DestroyBadge}. */
export interface DestroyBadgeProps {
  className?: string;
}

/**
 * A small destructive-toned "Destroy" tag.
 *
 * @returns A small destructive-toned "Destroy" tag.
 */
export function DestroyBadge({
  className = '',
}: DestroyBadgeProps): React.ReactElement {
  return (
    <Badge
      variant="destructive"
      data-testid="destroy-badge"
      className={`shrink-0 ${className}`}
    >
      Destroy
    </Badge>
  );
}
