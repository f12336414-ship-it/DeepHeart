import type { AvatarColor, OfficeBotState } from "../api/types";

const SHIRT_COLORS: Record<AvatarColor, { main: string; soft: string; stroke: string }> = {
  cyan: { main: "#06b6d4", soft: "#cffafe", stroke: "#0e7490" },
  emerald: { main: "#10b981", soft: "#d1fae5", stroke: "#047857" },
  amber: { main: "#f59e0b", soft: "#fef3c7", stroke: "#b45309" },
  violet: { main: "#8b5cf6", soft: "#ede9fe", stroke: "#6d28d9" },
  rose: { main: "#f43f5e", soft: "#ffe4e6", stroke: "#be123c" },
  sky: { main: "#38bdf8", soft: "#e0f2fe", stroke: "#0369a1" },
};

interface OfficeCharacterProps {
  botId: string;
  name: string;
  color: AvatarColor;
  state: OfficeBotState;
  size?: number;
}

export function OfficeCharacter({ botId, name, color, state, size = 76 }: OfficeCharacterProps) {
  const palette = SHIRT_COLORS[color] ?? SHIRT_COLORS.cyan;
  const isPatrick = botId === "dafeiyu" || name.includes("派大星");
  const isCoder = botId === "coder";
  const isReviewer = botId === "reviewer";
  const isArchived = state === "archived";

  const skinFill = isPatrick ? "#fda4af" : "#fde6d8";
  const skinStroke = isPatrick ? "#e11d48" : "#9a6b54";
  const torsoFill = isArchived ? "#71717a" : palette.main;
  const torsoStroke = isArchived ? "#52525b" : palette.stroke;

  return (
    <svg
      className={`office-char office-char--${state}`}
      width={size}
      height={size}
      viewBox="0 0 96 96"
      aria-hidden="true"
    >
      {/* Floor shadow */}
      <ellipse cx="48" cy="86" rx="25" ry="5" fill="currentColor" fillOpacity="0.16" />

      {/* Persona silhouette / body */}
      <g className="char-body-group">
        {isPatrick ? (
          /* Cute starfish buddy body silhouette behind clothes */
          <path
            d="M48 11 C53 11 56 22 57 31 L67 45 C71 49 69 57 63 59 L61 78 C61 82 54 83 52 78 L48 70 L44 78 C42 83 35 82 35 78 L33 59 C27 57 25 49 29 45 L39 31 C40 22 43 11 48 11 Z"
            fill={skinFill}
            stroke={skinStroke}
            strokeWidth="2"
            strokeLinejoin="round"
          />
        ) : (
          <>
            {/* Rounded torso */}
            <path
              d="M27 77 C27 60 35 53 48 53 C61 53 69 60 69 77 Z"
              fill={torsoFill}
              stroke={torsoStroke}
              strokeWidth="2"
            />
            {/* Shirt collar */}
            <path d="M41 53 L48 61 L55 53" fill="none" stroke="#ffffff" strokeOpacity="0.7" strokeWidth="2" />
            {/* Head */}
            <circle cx="48" cy="36" r="17" fill={skinFill} stroke={skinStroke} strokeWidth="2" />
            {/* Hair / Hat */}
            {isCoder ? (
              <>
                <path d="M31 33 C31 21 65 21 65 33 C59 27 37 27 31 33 Z" fill="#1e293b" />
                {/* Studio headphones */}
                <path d="M29 36 C29 20 67 20 67 36" fill="none" stroke={palette.main} strokeWidth="3.2" />
                <rect x="25.5" y="31" width="6" height="12" rx="3" fill={palette.main} />
                <rect x="64.5" y="31" width="6" height="12" rx="3" fill={palette.main} />
              </>
            ) : isReviewer ? (
              <path d="M31 31 C33 18 63 18 65 31 C56 24 40 24 31 31 Z" fill="#334155" />
            ) : (
              <path
                d="M31 32 C32 19 44 16 53 19 C61 21 65 26 65 32 C58 26 39 25 31 32 Z"
                fill={palette.stroke}
              />
            )}
          </>
        )}

        {/* Green floral shorts stripe for Patrick */}
        {isPatrick ? (
          <path
            d="M33 61 L63 61 L62 72 L52 72 L48 66 L44 72 L34 72 Z"
            fill="#84cc16"
            stroke="#4d7c0f"
            strokeWidth="1.6"
          />
        ) : null}

        {/* Glasses for Reviewer */}
        {isReviewer && !isPatrick ? (
          <g stroke="#0f172a" strokeWidth="1.8" fill="#ffffff" fillOpacity="0.35">
            <rect x="35" y="31.5" width="11" height="8" rx="2.5" />
            <rect x="50" y="31.5" width="11" height="8" rx="2.5" />
            <line x1="46" y1="35" x2="50" y2="35" />
          </g>
        ) : null}

        {/* Facial Expression by state */}
        {state === "sleeping" ? (
          <g stroke="#1e293b" strokeWidth="2" strokeLinecap="round" fill="none">
            <path d="M38 35 Q41 38 44 35" />
            <path d="M52 35 Q55 38 58 35" />
            <circle cx="48" cy="43" r="2.2" fill="#1e293b" fillOpacity="0.65" stroke="none" />
          </g>
        ) : state === "slacking" ? (
          <g stroke="#1e293b" strokeWidth="2" strokeLinecap="round" fill="none">
            {/* Happy relaxed eyes */}
            <path d="M38 36 Q41 32.5 44 36" />
            <path d="M52 36 Q55 32.5 58 36" />
            {/* Cozy smile */}
            <path d="M43 42 Q48 46.5 53 42" />
            {/* Blush */}
            <ellipse cx="36" cy="40.5" rx="2.4" ry="1.3" fill="#fb7185" fillOpacity="0.45" stroke="none" />
            <ellipse cx="60" cy="40.5" rx="2.4" ry="1.3" fill="#fb7185" fillOpacity="0.45" stroke="none" />
          </g>
        ) : state === "needs_boss" ? (
          <g>
            <circle cx="41.5" cy="35" r="2.3" fill="#0f172a" />
            <circle cx="54.5" cy="35" r="2.3" fill="#0f172a" />
            <ellipse cx="48" cy="43" rx="3" ry="2.2" fill="#b45309" />
          </g>
        ) : state === "error" ? (
          <g stroke="#1e293b" strokeWidth="2" strokeLinecap="round" fill="none">
            {/* Dizzy X / worried eyes */}
            <path d="M39 33 L43 37 M43 33 L39 37" />
            <path d="M53 33 L57 37 M57 33 L53 37" />
            <path d="M43 44 Q48 40 53 44" />
            {/* Sweat drop */}
            <path d="M64 25 C67 29 67 33 64 33 C61 33 61 29 64 25 Z" fill="#38bdf8" stroke="#0284c7" strokeWidth="1.2" />
          </g>
        ) : state === "archived" ? (
          <g stroke="#52525b" strokeWidth="1.8" strokeLinecap="round">
            <line x1="39" y1="36" x2="43" y2="36" />
            <line x1="53" y1="36" x2="57" y2="36" />
            <line x1="44" y1="43" x2="52" y2="43" />
          </g>
        ) : (
          /* Working / evolving / queued focused eyes */
          <g>
            <circle cx="41.5" cy="35.5" r="2.3" fill="#0f172a" />
            <circle cx="54.5" cy="35.5" r="2.3" fill="#0f172a" />
            <circle cx="42.3" cy="34.7" r="0.8" fill="#ffffff" />
            <circle cx="55.3" cy="34.7" r="0.8" fill="#ffffff" />
            <path d="M44 42.5 Q48 45 52 42.5" fill="none" stroke="#1e293b" strokeWidth="1.8" strokeLinecap="round" />
            {state === "working" ? (
              <>
                <line x1="38.5" y1="31.5" x2="44" y2="32.5" stroke="#1e293b" strokeWidth="1.6" strokeLinecap="round" />
                <line x1="57.5" y1="31.5" x2="52" y2="32.5" stroke="#1e293b" strokeWidth="1.6" strokeLinecap="round" />
              </>
            ) : null}
          </g>
        )}
      </g>

      {/* State-specific interactive props */}
      {state === "working" ? (
        <g className="char-prop-laptop">
          {/* Glowing desk & open laptop */}
          <rect x="18" y="74" width="60" height="6" rx="3" fill="#475569" />
          <path d="M29 55 L67 55 L63 74 L33 74 Z" fill="#1e293b" stroke={palette.main} strokeWidth="1.8" />
          <circle cx="48" cy="64" r="3.2" fill={palette.main} fillOpacity="0.9" />
          {/* Animated typing hands */}
          <circle className="char-hand-left" cx="35" cy="73" r="3.5" fill={skinFill} stroke={skinStroke} strokeWidth="1.4" />
          <circle className="char-hand-right" cx="61" cy="73" r="3.5" fill={skinFill} stroke={skinStroke} strokeWidth="1.4" />
        </g>
      ) : null}

      {state === "slacking" ? (
        <g className="char-prop-coffee">
          {/* Steaming coffee mug */}
          <rect x="61" y="57" width="13" height="14" rx="3" fill="#ffffff" stroke="#78350f" strokeWidth="1.8" />
          <path d="M74 60 C79 60 79 68 74 68" fill="none" stroke="#78350f" strokeWidth="1.8" />
          <rect x="63" y="59" width="9" height="3.5" rx="1" fill="#92400e" />
          <path className="char-steam char-steam-1" d="M64 53 Q62 49 65 46" fill="none" stroke="#94a3b8" strokeWidth="1.6" strokeLinecap="round" />
          <path className="char-steam char-steam-2" d="M70 53 Q72 48 69 44" fill="none" stroke="#94a3b8" strokeWidth="1.6" strokeLinecap="round" />
        </g>
      ) : null}

      {state === "sleeping" ? (
        <g className="char-prop-zzz" fill="#60a5fa" fontWeight="800" fontFamily="var(--font-mono)">
          <text className="zzz-1" x="63" y="29" fontSize="11">Z</text>
          <text className="zzz-2" x="72" y="21" fontSize="9">z</text>
          <text className="zzz-3" x="79" y="14" fontSize="7.5">z</text>
        </g>
      ) : null}

      {state === "needs_boss" ? (
        <g className="char-prop-wave">
          {/* Raised waving arm */}
          <path d="M66 56 L77 35" stroke={skinFill} strokeWidth="7" strokeLinecap="round" />
          <path d="M66 56 L77 35" stroke={skinStroke} strokeWidth="1.8" strokeLinecap="round" />
          {/* Amber alert badge */}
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
