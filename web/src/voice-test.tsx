import { Check, CircleCheck, CircleHelp, CircleX } from 'lucide-react'
import type { Member, SpeakerStats, Voice } from './api'

const sentences = [
  '今天晚上我们吃点什么好呢？',
  '明天早上七点半记得叫我起床。',
  '帮我看看外面是不是下雨了。',
  '我的手机刚才放在哪里了？',
  '周末我们一起出去玩吧。',
]

const total = ({ correct, wrong, unknown }: SpeakerStats) => correct + wrong + unknown
const accuracy = (correct: number, count: number) =>
  count ? Math.round((correct / count) * 1000) / 10 + '%' : '—'

export function TestPrompt({ voice }: { voice: Voice }) {
  const member = voice.members.find((m) => m.id === voice.expected)
  if (!member) return <h3>{voice.prompt}</h3>
  const index = total(voice.stats[member.id]) % sentences.length
  return (
    <>
      <div className="test-speaker">{member.name} · 可读下句或自由说一句</div>
      <h3>{sentences[index]}</h3>
    </>
  )
}

export function SpeakerPicker({
  members,
  selected,
  onSelect,
  next,
  disabled,
}: {
  members: Member[]
  selected: string | null | undefined
  onSelect: (id: string | null) => void
  next: boolean
  disabled: boolean
}) {
  const label = next ? '下一句谁说？' : '选择实际说话人'
  return (
    <fieldset className="speaker-picker" disabled={disabled} aria-label={label}>
      <div className="flex items-center justify-between">
        <strong>{label}</strong>
        <button
          className="unscored"
          title="仅查看识别结果，不计入本轮统计"
          aria-pressed={selected === null}
          onClick={() => onSelect(null)}
        >
          {selected === null && <Check size={15} />}
          不计分
        </button>
      </div>
      <div className="speaker-options">
        {members.map(({ id, name }) => (
          <button
            key={id}
            aria-label={'选择 ' + name}
            aria-pressed={selected === id}
            onClick={() => onSelect(id)}
          >
            <span>{id}</span>
            <strong>{name}</strong>
            {selected === id && <Check size={16} />}
          </button>
        ))}
      </div>
    </fieldset>
  )
}

function Prediction({ result, actual }: {
  result: NonNullable<Voice['result']>
  actual?: Member
}) {
  const missed = actual && result.speaker !== actual.id
  const verdict = !actual ? '不计分' : !result.speaker ? '未识别' : missed ? '认错' : '认对'
  const Icon = !actual || !result.speaker ? CircleHelp : missed ? CircleX : CircleCheck
  const prediction = result.name ? '识别为' + result.name : '未识别到已登记成员'
  const detail = missed ? '实际是' + actual.name + (result.name ? '，' + prediction : '') : prediction
  return (
    <div role="status" className={'probe-result' + (missed ? ' missed' : '')}>
      <div className="flex items-center gap-2 flex-wrap">
        <span className="flex items-center gap-1"><Icon size={18} /><strong>{verdict}</strong></span>
        <span className="wrap-anywhere">{detail}</span>
      </div>
      <small><span>相似度 {result.score.toFixed(3)}</span> {result.margin !== null && <span>分差 {result.margin.toFixed(3)}</span>}</small>
    </div>
  )
}

const sum = (stats: Voice['stats']) => Object.values(stats).reduce((acc, row) => ({
  correct: acc.correct + row.correct,
  wrong: acc.wrong + row.wrong,
  unknown: acc.unknown + row.unknown,
}), { correct: 0, wrong: 0, unknown: 0 })

export function TestReport({ voice }: { voice: Voice }) {
  const { members, stats, expected } = voice
  const result = voice.result!
  if (members.length === 1) {
    const member = members[0]
    const hits = stats[member.id].correct
    const count = total(stats[member.id])
    return (
      <section className="wrap-anywhere" aria-label="本人声纹测试">
        <strong>仅验证声音是否像本人 · {member.name}</strong>
        <div role="status" className={'probe-result my-2' + (result.speaker ? '' : ' missed')}>
          <div>{result.speaker ? '符合本人声纹' : '未匹配本人声纹'} · 相似度 {result.score.toFixed(3)}</div>
          <div>本轮匹配 {hits}/{count} 句 · 匹配率 {accuracy(hits, count)}</div>
        </div>
        <small>{!expected && '本句不计分。'}只有 1 位成员，暂时无法比较不同家人的声音。</small>
      </section>
    )
  }
  const actual = members.find((m) => m.id === expected)
  const rows = members.map((m) => ({ ...m, ...stats[m.id], count: total(stats[m.id]) }))
  const totals = sum(stats)
  const hits = totals.correct, count = total(totals)
  return (
    <>
      <Prediction result={result} actual={actual} />
      <section className="scoreboard">
        <div className="flex items-center justify-between gap-2">
          <strong>本轮准确率</strong>
          <span>认对 {hits}/{count} 句</span>
          <b>{accuracy(hits, count)}</b>
        </div>
        <table aria-label="本轮识别准确率">
          <thead>
            <tr>
              <th scope="col">成员</th>
              <th scope="col">认对/总数</th>
              <th scope="col">认错</th>
              <th scope="col">未识别</th>
              <th scope="col">准确率</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.id}>
                <th scope="row">{row.name}</th>
                <td>{row.correct}/{row.count}</td>
                <td>{row.wrong}</td>
                <td>{row.unknown}</td>
                <td>{accuracy(row.correct, row.count)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        <small>认错和未识别均计入总数。结束后清空本轮结果。</small>
      </section>
    </>
  )
}
