import { memo } from 'react'

// A drawn device, with a recessed acoustic grille and a live LED ring.
export const Puck = memo(function Puck({ online }: { online: boolean }) {
  return (
    <svg className="puck" viewBox="0 0 340 230" fill="none" aria-hidden>
      <defs>
        <linearGradient id="case" x1="0" x2="1" y2="0">
          <stop stopColor="#263735" />
          <stop offset=".06" stopColor="#516361" />
          <stop offset=".21" stopColor="#263a38" />
          <stop offset=".57" stopColor="#0a1d1c" />
          <stop offset=".91" stopColor="#132724" />
          <stop offset="1" stopColor="#394d49" />
        </linearGradient>
        <linearGradient id="rim" x1=".1" y1="0" x2=".75" y2="1">
          <stop stopColor="#afc8be" />
          <stop offset=".24" stopColor="#536866" />
          <stop offset=".65" stopColor="#253a38" />
          <stop offset="1" stopColor="#6c837e" />
        </linearGradient>
        <linearGradient id="face" x1="0" y1="0" x2=".75" y2=".9">
          <stop stopColor="#556967" />
          <stop offset=".51" stopColor="#273b39" />
          <stop offset="1" stopColor="#152826" />
        </linearGradient>
        <linearGradient id="led" x1="0" x2="1" y2="0">
          <stop stopColor="#71e9b8" />
          <stop offset=".32" stopColor="#cdf5a1" />
          <stop offset="1" stopColor="#52ddb4" />
        </linearGradient>
        <filter id="glow" x="-100%" y="-100%" width="300%" height="300%">
          <feGaussianBlur stdDeviation="4" />
        </filter>
        <filter id="shade" x="-60%" y="-80%" width="220%" height="260%">
          <feGaussianBlur stdDeviation="12" />
        </filter>
        <pattern id="mesh" patternUnits="userSpaceOnUse" width="4.8" height="4.8">
          <circle cx="1.25" cy="1.5" r="1.15" fill="#82928b" fillOpacity=".52" />
          <circle cx="1.2" cy="1.1" r="1.15" fill="#071716" />
          <circle cx="3.65" cy="3.9" r="1.15" fill="#82928b" fillOpacity=".52" />
          <circle cx="3.6" cy="3.5" r="1.15" fill="#071716" />
        </pattern>
      </defs>
      <ellipse cx="178" cy="151" rx="120" ry="56" fill="#00150f" opacity=".69" filter="url(#shade)" />
      <g transform="rotate(-10 170 116)">
        <path d="M40 95v36a130 72 0 0 0 260 0V95Z" fill="url(#case)" />
        <ellipse cx="170" cy="95" rx="130" ry="73" fill="url(#rim)" />
        <ellipse cx="170" cy="95" rx="128.5" ry="71.4" fill="url(#face)" />
        <g transform="translate(170 95) scale(1 .55)">
          <circle r="114" fill="url(#mesh)" />
          <circle r="119" stroke="#101c18" strokeWidth="6" />
          {online && <circle r="119" filter="url(#glow)" stroke="#68f9b2" strokeWidth="8" opacity=".76" />}
          <circle r="119" stroke={online ? 'url(#led)' : '#637472'} strokeWidth="3.8" />
          <circle r="40" fill="url(#face)" stroke="#132624" strokeWidth="2" />
          <circle r="36" fill="#203331" />
          <g stroke="#d6e6d9" opacity=".78" strokeWidth="4.1" strokeLinecap="round">
            <path d="M-17 -3v7M-8 -11v23M1 -18v36M10 -8v17M19 -3v6" />
          </g>
          {[0, 90, 180, 270].map((a) => (
            <g key={a} transform={'rotate(' + a + ')'}>
              <circle cy="-89" r="8.7" fill="#344744" />
              <circle cy="-89" r="5.8" fill="#101e1c" stroke="#65736e" strokeWidth="1.2" />
            </g>
          ))}
        </g>
        <path d="M88 171q7 4 15 5" stroke="#071414" strokeWidth="6" strokeLinecap="round" />
        <circle cx="193" cy="183" r="2.4" fill={online ? '#baf39e' : '#566660'} />
      </g>
    </svg>
  )
})

export function Meter({ levels, compact = false }: { levels: number[]; compact?: boolean }) {
  const bars = compact ? 64 : 120
  const values = levels.slice(-bars)
  return (
    <div className={'meter ' + (compact ? 'mini' : '')} aria-hidden>
      {Array.from({ length: bars }, (_, i) => {
        const value = values[i - bars + values.length] ?? -90
        const size = Math.min(1, Math.max(0, (value + 79) / 65))
        return <i key={i} style={{ height: Math.max(3, 100 * size ** 1.55) + '%' }} />
      })}
    </div>
  )
}
