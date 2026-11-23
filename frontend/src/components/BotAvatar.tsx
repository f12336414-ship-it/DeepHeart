import type { AvatarColor, AvatarShape, UiProfile } from "../api/types";

const COLOR_HEX: Record<AvatarColor, string> = {
  cyan: "#06b6d4",
  emerald: "#10b981",
  amber: "#f59e0b",
  violet: "#8b5cf6",
  rose: "#f43f5e",
  sky: "#38bdf8",
};

export type AvatarStateTone = "running" | "waiting" | "active" | "archived";

interface BotAvatarProps {
  profile: UiProfile;
  size?: number;
  stateTone?: AvatarStateTone;
  label?: string;
}

function renderGlyph(shape: AvatarShape, color: string) {
  switch (shape) {
    case "circle":
      return (
        <>
          <circle cx="16" cy="16" r="12" fill={color} fillOpacity="0.18" stroke={color} strokeWidth="1.8" />
          <circle cx="16" cy="16" r="4.5" fill={color} />
        </>
      );
    case "squircle":
      return (
        <>
          <rect x="4" y="4" width="24" height="24" rx="7" fill={color} fillOpacity="0.18" stroke={color} strokeWidth="1.8" />
          <rect x="12" y="12" width="8" height="8" rx="2.5" fill={color} />
        </>
      );
    case "hex":
      return (
        <>
          <polygon
            points="16,3 27,9.5 27,22.5 16,29 5,22.5 5,9.5"
            fill={color}
            fillOpacity="0.18"
            stroke={color}
            strokeWidth="1.8"
          />
          <polygon points="16,10 21,13 21,19 16,22 11,19 11,13" fill={color} />
        </>
      );
    case "diamond":
      return (
        <>
          <polygon points="16,3 29,16 16,29 3,16" fill={color} fillOpacity="0.18" stroke={color} strokeWidth="1.8" />
          <polygon points="16,10 22,16 16,22 10,16" fill={color} />
        </>
      );
    case "orbit":
      return (
        <>
          <circle cx="16" cy="16" r="11.5" fill={color} fillOpacity="0.14" stroke={color} strokeWidth="1.6" strokeDasharray="3.5 2.5" />
          <ellipse cx="16" cy="16" rx="13" ry="5.5" transform="rotate(-24 16 16)" fill="none" stroke={color} strokeWidth="1.6" />
          <circle cx="16" cy="16" r="3.6" fill={color} />
        </>
      );
    case "prism":
      return (
        <>
          <polygon points="16,3 28,26 4,26" fill={color} fillOpacity="0.18" stroke={color} strokeWidth="1.8" strokeLinejoin="round" />
          <polygon points="16,12 22,22 10,22" fill={color} />
        </>
      );
  }
}

export function BotAvatar({ profile, size = 32, stateTone, label }: BotAvatarProps) {
  const accent = COLOR_HEX[profile.color] ?? COLOR_HEX.cyan;
  return (
    <span className="avatar-wrap" style={{ width: size, height: size }}>
      <svg
        width={size}
        height={size}
        viewBox="0 0 32 32"
        role={label ? "img" : undefined}
        aria-label={label}
        aria-hidden={label ? undefined : true}
      >
        {renderGlyph(profile.shape, accent)}
      </svg>
      {stateTone ? <span className={`avatar-state-dot ${stateTone}`} aria-hidden="true" /> : null}
    </span>
  );
}
