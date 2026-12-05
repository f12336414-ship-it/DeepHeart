import type { AvatarColor, OfficeBotState } from "../api/types";

const SHIRT_COLORS: Record<AvatarColor, { main: string; soft: string; stroke: string }> = {
  cyan: { main: "#06b6d4", soft: "#cffafe", stroke: "#0e7490" },
  emerald: { main: "#10b981", soft: "#d1fae5", stroke: "#047857" },
  amber: { main: "#f59e0b", soft: "#fef3c7", stroke: "#b45309" },
  violet: { main: "#8b5cf6", soft: "#ede9fe", stroke: "#6d28d9" },
  rose: { main: "#f43f5e", soft: "#ffe4e6", stroke: "#be123c" },
  sky: { main: "#38bdf8", soft: "#e0f2fe", stroke: "#0369a1" },
};

type BotOutfit =
  | "patrick"
  | "coder"
  | "reviewer"
  | "analyst"
  | "github"
  | "xiaohongshu"
  | "csdn"
  | "liepin"
  | "email"
  | "default";

function resolveOutfit(botId: string, name: string): BotOutfit {
  if (botId === "dafeiyu" || name.includes("派大星")) return "patrick";
  if (botId === "coder") return "coder";
  if (botId === "reviewer") return "reviewer";
  if (botId === "analyst") return "analyst";
  if (botId.includes("github") || name.includes("GitHub")) return "github";
  if (botId.includes("xiaohongshu") || name.includes("小红书")) return "xiaohongshu";
  if (botId.includes("csdn") || name.includes("CSDN")) return "csdn";
  if (botId.includes("liepin") || name.includes("猎聘")) return "liepin";
  if (botId.includes("email") || name.includes("邮箱")) return "email";
  return "default";
}

interface OfficeCharacterProps {
  botId: string;
  name: string;
  color: AvatarColor;
  state: OfficeBotState;
  size?: number;
}

export function OfficeCharacter({ botId, name, color, state, size = 76 }: OfficeCharacterProps) {
  const palette = SHIRT_COLORS[color] ?? SHIRT_COLORS.cyan;
  const outfit = resolveOutfit(botId, name);
  const isPatrick = outfit === "patrick";
  const isArchived = state === "archived";
  const isSeated = state === "working" || state === "queued" || state === "sleeping";

  const skinFill = isPatrick ? "#fda4af" : "#fde6d8";
  const skinStroke = isPatrick ? "#e11d48" : "#9a6b54";
  const torsoFill = isArchived
    ? "#71717a"
    : outfit === "coder"
      ? "#1e293b"
      : outfit === "github"
        ? "#0f766e"
        : outfit === "xiaohongshu"
          ? "#e11d48"
          : outfit === "csdn"
            ? "#2563eb"
            : outfit === "liepin"
              ? "#be185d"
              : outfit === "email"
                ? "#0284c7"
                : palette.main;
  const torsoStroke = isArchived ? "#52525b" : outfit === "coder" ? "#0f172a" : palette.stroke;

  return (
    <svg
      className={`office-char office-char--${state}`}
      width={size}
      height={size}
      viewBox="0 0 96 104"
      aria-hidden="true"
    >
      {/* Floor contact shadow */}
      <ellipse cx="48" cy="95" rx="23" ry="5" fill="currentColor" fillOpacity="0.18" />

      {/* Persona full/upper body */}
      <g className="char-body-group">
        {/* Legs & shoes when standing/wandering/reporting/repairing */}
        {!isPatrick && !isSeated ? (
          <g className="char-legs">
            <rect x="38" y="74" width="6.5" height="16" rx="3" fill="#334155" />
            <rect x="51.5" y="74" width="6.5" height="16" rx="3" fill="#334155" />
            <ellipse cx="41" cy="91.5" rx="5.5" ry="3" fill="#0f172a" />
            <ellipse cx="55" cy="91.5" rx="5.5" ry="3" fill="#0f172a" />
          </g>
        ) : null}

        {isPatrick ? (
          /* Cute starfish buddy body silhouette */
          <path
            d="M48 11 C53 11 56 22 57 31 L67 45 C71 49 69 57 63 59 L61 84 C61 89 54 90 52 84 L48 74 L44 84 C42 90 35 89 35 84 L33 59 C27 57 25 49 29 45 L39 31 C40 22 43 11 48 11 Z"
            fill={skinFill}
            stroke={skinStroke}
            strokeWidth="2"
            strokeLinejoin="round"
          />
        ) : (
          <>
            {/* Rounded torso / jacket */}
            <path
              d="M28 77 C28 59 35 52 48 52 C61 52 68 59 68 77 Z"
              fill={torsoFill}
              stroke={torsoStroke}
              strokeWidth="2"
            />
            {/* Role outfit details */}
            {outfit === "analyst" || outfit === "default" ? (
              <>
                <path d="M40 52 L48 61 L56 52" fill="#ffffff" fillOpacity="0.88" />
                <path d="M46.5 60 L49.5 60 L50.5 72 L48 75 L45.5 72 Z" fill={palette.stroke} />
              </>
            ) : outfit === "coder" ? (
              <>
                <path d="M39 53 Q48 60 57 53" fill="none" stroke={palette.main} strokeWidth="2.2" />
                <line x1="48" y1="58" x2="48" y2="75" stroke="#475569" strokeWidth="1.6" />
              </>
            ) : outfit === "liepin" ? (
              <>
                <path d="M40 52 L48 64 L56 52" fill="#ffffff" fillOpacity="0.92" />
                <circle cx="56" cy="63" r="2.3" fill="#fbbf24" />
              </>
            ) : outfit === "email" ? (
              <>
                {/* Mail carrier diagonal strap & bag */}
                <path d="M35 54 L61 75" stroke="#fde047" strokeWidth="3" strokeLinecap="round" />
                <rect x="57" y="64" width="11" height="9" rx="2" fill="#facc15" stroke="#a16207" strokeWidth="1.4" />
              </>
            ) : (
              <path d="M41 53 L48 60 L55 53" fill="none" stroke="#ffffff" strokeOpacity="0.78" strokeWidth="2" />
            )}

            {/* Left resting arm when standing/slacking */}
            {!isSeated ? (
              <path
                d="M29 58 C24 63 24 70 28 74"
                fill="none"
                stroke={torsoStroke}
                strokeWidth="4.2"
                strokeLinecap="round"
              />
            ) : null}

            {/* Head */}
            <circle cx="48" cy="35" r="16.8" fill={skinFill} stroke={skinStroke} strokeWidth="2" />

            {/* Role-distinctive Hair & Accessories */}
            {outfit === "coder" ? (
              <>
                <path d="M31 32 C31 20 65 20 65 32 C59 26 37 26 31 32 Z" fill="#1e293b" />
                {/* Studio headphones */}
                <path d="M29 35 C29 19 67 19 67 35" fill="none" stroke={palette.main} strokeWidth="3.2" />
                <rect x="25.5" y="30" width="6" height="12" rx="3" fill={palette.main} />
                <rect x="64.5" y="30" width="6" height="12" rx="3" fill={palette.main} />
              </>
            ) : outfit === "reviewer" ? (
              <>
                <path d="M31 30 C33 17 63 17 65 30 C56 23 40 23 31 30 Z" fill="#334155" />
                {/* Reviewer round glasses */}
                <g stroke="#0f172a" strokeWidth="1.8" fill="#ffffff" fillOpacity="0.35">
                  <rect x="35" y="30.5" width="11" height="8" rx="2.5" />
                  <rect x="50" y="30.5" width="11" height="8" rx="2.5" />
                  <line x1="46" y1="34" x2="50" y2="34" />
                </g>
              </>
            ) : outfit === "xiaohongshu" ? (
              <>
                {/* Stylish beret */}
                <path d="M30 28 C28 16 64 14 66 26 C57 22 38 23 30 28 Z" fill="#9f1239" stroke="#881337" strokeWidth="1.5" />
                <circle cx="46" cy="17" r="2.2" fill="#881337" />
              </>
            ) : outfit === "github" ? (
              /* Cozy dev beanie */
              <path d="M31 29 C32 15 64 15 65 29 Z" fill="#115e59" stroke="#134e4a" strokeWidth="1.5" />
            ) : outfit === "email" ? (
              /* Courier visor cap */
              <>
                <path d="M31 28 C32 16 64 16 65 28 Z" fill="#0369a1" />
                <path d="M31 28 L68 29 C65 31 45 30 31 28 Z" fill="#075985" />
              </>
            ) : outfit === "csdn" ? (
              <path d="M31 30 C33 18 63 18 65 30 C57 24 39 24 31 30 Z" fill="#1d4ed8" />
            ) : outfit === "liepin" ? (
              <path d="M31 31 C31 19 46 15 56 19 C63 22 65 26 65 31 C58 25 38 25 31 31 Z" fill="#4c1d95" />
            ) : (
              <path
                d="M31 31 C32 18 44 15 53 18 C61 20 65 25 65 31 C58 25 39 24 31 31 Z"
                fill={palette.stroke}
              />
            )}
          </>
        )}

        {/* Green floral shorts for Patrick */}
        {isPatrick ? (
          <g>
            <path
              d="M33 61 L63 61 L62 74 L52 74 L48 67 L44 74 L34 74 Z"
              fill="#84cc16"
              stroke="#4d7c0f"
              strokeWidth="1.6"
            />
            <circle cx="40" cy="67" r="2" fill="#a855f7" />
            <circle cx="56" cy="67" r="2" fill="#a855f7" />
          </g>
        ) : null}

        {/* Facial Expression by state */}
        {state === "sleeping" ? (
          <g stroke="#1e293b" strokeWidth="2" strokeLinecap="round" fill="none">
            <path d="M38 34 Q41 37 44 34" />
            <path d="M52 34 Q55 37 58 34" />
            <circle cx="48" cy="42" r="2.2" fill="#1e293b" fillOpacity="0.65" stroke="none" />
          </g>
        ) : state === "slacking" ? (
          <g stroke="#1e293b" strokeWidth="2" strokeLinecap="round" fill="none">
            <path d="M38 35 Q41 31.5 44 35" />
            <path d="M52 35 Q55 31.5 58 35" />
            <path d="M43 41.5 Q48 46 53 41.5" />
            <ellipse cx="36" cy="39.5" rx="2.4" ry="1.3" fill="#fb7185" fillOpacity="0.45" stroke="none" />
            <ellipse cx="60" cy="39.5" rx="2.4" ry="1.3" fill="#fb7185" fillOpacity="0.45" stroke="none" />
          </g>
        ) : state === "needs_boss" ? (
          <g>
            <circle cx="41.5" cy="34" r="2.3" fill="#0f172a" />
            <circle cx="54.5" cy="34" r="2.3" fill="#0f172a" />
            <ellipse cx="48" cy="42" rx="3" ry="2.2" fill="#b45309" />
          </g>
        ) : state === "error" ? (
          <g stroke="#1e293b" strokeWidth="2" strokeLinecap="round" fill="none">
            <path d="M39 32 L43 36 M43 32 L39 36" />
            <path d="M53 32 L57 36 M57 32 L53 36" />
            <path d="M43 43 Q48 39 53 43" />
            <path d="M64 24 C67 28 67 32 64 32 C61 32 61 28 64 24 Z" fill="#38bdf8" stroke="#0284c7" strokeWidth="1.2" />
          </g>
        ) : state === "archived" ? (
          <g stroke="#52525b" strokeWidth="1.8" strokeLinecap="round">
            <line x1="39" y1="35" x2="43" y2="35" />
            <line x1="53" y1="35" x2="57" y2="35" />
            <line x1="44" y1="42" x2="52" y2="42" />
          </g>
        ) : (
          <g>
            <circle cx="41.5" cy="34.5" r="2.3" fill="#0f172a" />
            <circle cx="54.5" cy="34.5" r="2.3" fill="#0f172a" />
            <circle cx="42.3" cy="33.7" r="0.8" fill="#ffffff" />
            <circle cx="55.3" cy="33.7" r="0.8" fill="#ffffff" />
            <path d="M44 41.5 Q48 44 52 41.5" fill="none" stroke="#1e293b" strokeWidth="1.8" strokeLinecap="round" />
            {state === "working" ? (
              <>
                <line x1="38.5" y1="30.5" x2="44" y2="31.5" stroke="#1e293b" strokeWidth="1.6" strokeLinecap="round" />
                <line x1="57.5" y1="30.5" x2="52" y2="31.5" stroke="#1e293b" strokeWidth="1.6" strokeLinecap="round" />
              </>
            ) : null}
          </g>
        )}
      </g>

      {/* State-specific interactive props */}
      {state === "working" ? (
        <g className="char-prop-laptop">
          <rect x="20" y="75" width="56" height="5.5" rx="2.5" fill="#475569" />
          <path d="M30 56 L66 56 L62 75 L34 75 Z" fill="#0f172a" stroke={palette.main} strokeWidth="1.8" />
          <circle cx="48" cy="65" r="3.2" fill={palette.main} fillOpacity="0.92" />
          <circle className="char-hand-left" cx="35" cy="74" r="3.5" fill={skinFill} stroke={skinStroke} strokeWidth="1.4" />
          <circle className="char-hand-right" cx="61" cy="74" r="3.5" fill={skinFill} stroke={skinStroke} strokeWidth="1.4" />
        </g>
      ) : null}

      {state === "slacking" ? (
        <g className="char-prop-coffee">
          <rect x="61" y="57" width="13" height="14" rx="3" fill="#ffffff" stroke="#78350f" strokeWidth="1.8" />
          <path d="M74 60 C79 60 79 68 74 68" fill="none" stroke="#78350f" strokeWidth="1.8" />
          <rect x="63" y="59" width="9" height="3.5" rx="1" fill="#92400e" />
          <path className="char-steam char-steam-1" d="M64 53 Q62 49 65 46" fill="none" stroke="#94a3b8" strokeWidth="1.6" strokeLinecap="round" />
          <path className="char-steam char-steam-2" d="M70 53 Q72 48 69 44" fill="none" stroke="#94a3b8" strokeWidth="1.6" strokeLinecap="round" />
        </g>
      ) : null}

      {state === "sleeping" ? (
        <g className="char-prop-zzz" fill="#60a5fa" fontWeight="800" fontFamily="var(--font-mono)">
          <text className="zzz-1" x="63" y="28" fontSize="11">Z</text>
          <text className="zzz-2" x="72" y="20" fontSize="9">z</text>
          <text className="zzz-3" x="79" y="13" fontSize="7.5">z</text>
        </g>
      ) : null}

      {state === "needs_boss" ? (
        <g className="char-prop-wave">
          <path d="M66 56 L77 35" stroke={skinFill} strokeWidth="7" strokeLinecap="round" />
          <path d="M66 56 L77 35" stroke={skinStroke} strokeWidth="1.8" strokeLinecap="round" />
          <circle cx="77" cy="20" r="9.5" fill="#f59e0b" stroke="#ffffff" strokeWidth="1.8" />
          <text x="77" y="24" textAnchor="middle" fill="#ffffff" fontSize="12" fontWeight="800">!</text>
        </g>
      ) : null}

      {(state === "evolving" || state === "error") ? (
        <g className="char-prop-wrench">
          <path
            d="M64 68 L77 52"
            stroke={state === "error" ? "#ef4444" : "#8b5cf6"}
            strokeWidth="4.5"
            strokeLinecap="round"
          />
          <circle
            cx="78"
            cy="50"
            r="5.5"
            fill="none"
            stroke={state === "error" ? "#ef4444" : "#8b5cf6"}
            strokeWidth="2.8"
          />
        </g>
      ) : null}
    </svg>
  );
}
