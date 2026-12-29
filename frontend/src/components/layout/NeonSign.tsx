// The header's storefront sign: the owner-approved neon artwork (frontend/public/assets/record-store,
// provenance in its README). The full sign at its native 3:1 from sm up; the record crop on a phone.
// The owner's transparent neon (REQ-4), composited normally over the header boards: no blend or mask.
// Decorative pixels: the wrapper carries the one accessible name.
export const NEON_SIGN_SRC = '/assets/record-store/neon-sign.webp';
export const NEON_ICON_SRC = '/assets/record-store/neon-icon.webp';

export function NeonSign() {
  return (
    <span aria-label="Beets Web Manager" className="neon-sign" data-testid="neon-sign" role="img">
      <picture>
        <source media="(min-width: 40rem)" srcSet={NEON_SIGN_SRC} width={2172} height={724} />
        <img alt="" className="neon-sign-art" decoding="async" height={256} src={NEON_ICON_SRC} width={256} />
      </picture>
    </span>
  );
}
