import { lazy, Suspense, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { createRoot } from 'react-dom/client'
import {
  Activity,
  BookMarked,
  BookOpen,
  ArrowRight,
  AudioLines,
  CheckCircle2,
  CircleHelp,
  Database,
  EarOff,
  Fingerprint,
  Headphones,
  House,
  Info,
  LoaderCircle,
  LockKeyhole,
  MessageCircle,
  MessagesSquare,
  Mic,
  Smartphone,
  Pause,
  Pencil,
  Play,
  Plus,
  Puzzle,
  Radio,
  RotateCcw,
  ScanFace,
  ShieldCheck,
  SlidersHorizontal,
  Square,
  Trash2,
  UsersRound,
  Wifi,
  WifiOff,
  type LucideIcon,
} from 'lucide-react'
import { Meter, Puck } from './graphics'
import { onPhone, useLive, type Command, type Member, type Model, type State } from './api'
import { SpeakerPicker, TestPrompt, TestReport } from './voice-test'
import { RegistrationForm, memberStatus } from './voice-setup'
import './style.css'
import { CaptureReport } from './capture'
import { HotwordsPanel } from './hotwords-panel'
import { Head, Modal, Feedback } from './layout'
import { Household } from './household'
import { PairPhone, PhoneAccess, PhoneSession } from './phone-access'
import { QaModel } from './qa-model'
import { Timers } from './timers'
import { RoomHealth } from './room-health'
import { ConfigGuide } from './config-guide'

const Plugins = lazy(() => import('./plugins'))
type Page = 'home' | 'family' | 'speech' | 'memory' | 'qa-model' | 'members' | 'auto-capture' | 'guide' | 'plugins'
const nav: [Page, string, LucideIcon][] = [
  ['home', '总览', House],
  ['memory', '家庭记忆', BookOpen],
  ['family', '声纹设置', UsersRound],
  ['speech', '语音识别', AudioLines],
]
if (!onPhone) nav.push(['qa-model', '语音与播报', MessagesSquare], ['plugins', '插件', Puzzle])
type Dialog = {
  kind: 'phone' | 'help' | 'setup' | 'test' | 'cancel' | 'forget' | 'rename' | 'switch'
  member?: Member
  model?: Model
}
type Props = { s: State; send: Command; open: (d: Dialog) => void; go: (p: Page) => void; pending: boolean }
const activeModel = (s: State) => s.models.find((m) => m.id === s.model)?.name ?? s.model.split('/').at(-1)
const duration = (n: number) =>
  [Math.floor(n / 3600), Math.floor(n / 60) % 60, n % 60].map((v) => String(v).padStart(2, '0')).join(':')
const currentPage = (): Page => location.hash === '#members'
  ? 'members'
  : location.hash === '#auto-capture'
    ? 'auto-capture'
    : location.hash === '#guide'
      ? 'guide'
      : nav.find(([key]) => location.hash === '#' + key)?.[0] ?? 'home'
const isBusy = (s: State) => !!s.switching || !!s.speakerSwitching || s.mode !== 'normal'
const speakerName = 'ERes2NetV2 加强版'

function Badge({
  children,
  quiet = false,
  warn = false,
}: {
  children: ReactNode
  quiet?: boolean
  warn?: boolean
}) {
  return (
    <span className={'badge ' + (warn ? 'warn' : quiet ? 'quiet' : '')}>
      <i />
      {children}
    </span>
  )
}
function Device({ s }: { s: State }) {
  const { online, rate, channels, levels, loss, source, device, output } = s.mic
  const isMacMic = source === 'mac'
  const muted = s.paused && s.mode === 'normal'
  const level = online && !muted && levels.length ? Math.max(...levels.slice(-4)) : null
  return (
    <section className="device" aria-label="客厅麦克风">
      <div className="device-pattern" />
      <Puck online={online && !muted} />
      <div className="relative flex flex-wrap items-center gap-3">
        <h2>{isMacMic ? 'Mac 测试麦克风' : '客厅麦克风'}</h2>
        <Badge quiet={!online || muted}>{!online ? '离线' : muted ? '已暂停' : '在线'}</Badge>
        {output === 'mac' && <Badge quiet>Mac 播报</Badge>}
      </div>
      <div className="device-id">{isMacMic ? (device || 'Mac 本机麦克风') : 'ReSpeaker XVF3800'}</div>
      <div className="device-readout">
        <span className="number">{level === null ? '—' : level.toFixed(1)}</span> dBFS
      </div>
      <Meter levels={level === null ? [] : levels} />
      <div className="device-info flex items-center">
        <span>{isMacMic ? <Mic size={15} /> : online ? <Wifi size={15} /> : <WifiOff size={15} />} {isMacMic ? 'Mac 本机' : 'Wi-Fi'}</span>
        <span>{rate ? rate / 1000 + ' kHz' : '— kHz'}</span>
        <span>{!channels ? '—' : channels === 2 ? '双声道' : '单声道'}</span>
        <span>丢包率 {online ? loss.toFixed(2) + '%' : '—'}</span>
      </div>
    </section>
  )
}
function ServiceRow({
  icon: Icon,
  label,
  sub,
  status,
  quiet = false,
  warn = false,
  href,
}: {
  icon: LucideIcon
  label: string
  sub: string
  status: string
  quiet?: boolean
  warn?: boolean
  href?: string
}) {
  const inner = (
    <>
      <div className="service-icon">
        <Icon size={20} />
      </div>
      <div className="min-w-0">
        <strong>{label}</strong>
        <small>{sub}</small>
      </div>
      <Badge quiet={quiet} warn={warn}>
        {status}
      </Badge>
    </>
  )
  return href ? (
    <a className="service-row service-row-link" href={href}>
      {inner}
    </a>
  ) : (
    <div className="service-row">{inner}</div>
  )
}
function Home({ s, open, go, send, pending }: Props) {
  const { roster } = s
  const autoCapture = !!s.autoCapture
  const acSummary = s.autoCaptureSummary
  const acPending = acSummary?.pendingCount ?? 0
  const acBuffered = acSummary?.buffered ?? 0
  const recording = !s.paused && !isBusy(s) && s.mic.online
  const state = s.paused
    ? '监听已暂停'
    : s.switching || s.speakerSwitching
      ? '模型加载中'
      : s.mode === 'voice'
        ? '声纹操作中'
        : s.mode === 'transcribe'
          ? '转写测试中'
          : !s.mic.online
            ? '等待麦克风连接'
            : '正在监听'
  const actions: [LucideIcon, string, string, () => void, string][] = [
    [
      Fingerprint,
      roster.members.length ? '管理声纹' : '登记声纹',
      roster.members.length ? '管理成员和识别设置' : '让助手分辨不同的家人',
      () => (roster.members.length || s.speakerNeedsRetry ? go('family') : open({ kind: 'setup' })),
      'mint',
    ],
    [SlidersHorizontal, '切换转写模型', '选择本机的语音转写模型', () => go('speech'), 'sand'],
    [Headphones, '转写测试', '试说一句，查看识别效果', () => open({ kind: 'test' }), 'blue'],
  ]
  return (
    <>
      <Head
        title="家庭总览"
        copy={
          <>
            <span className={'recording ' + (!recording ? 'inactive' : '')}>
              <i />
              {state}
            </span>
            <span className="sep" />
            已运行 <span className="num">{duration(s.uptime)}</span>
          </>
        }
      >
        <button
          className="btn primary pause"
          disabled={pending || s.mode !== 'normal'}
          onClick={() => send(s.paused ? 'resume' : 'pause')}
        >
          {s.paused ? <Play size={16} /> : <Pause size={16} />} {s.paused ? '恢复监听' : '暂停监听'}
        </button>
      </Head>
      <div className="home-grid">
        <Device s={s} />
        <section className="card service-card">
          <div className="health-heading">
            <h2>服务状态</h2>
            {!onPhone && <RoomHealth paused={s.paused || s.mode !== 'normal' || !!s.switching || !!s.speakerSwitching} />}
          </div>
          <ServiceRow
            icon={AudioLines}
            label="语音转写"
            sub={activeModel(s) || '本机引擎'}
            status={s.switching ? '加载中' : '已就绪'}
          />
          <ServiceRow
            icon={ScanFace}
            label="声纹识别"
            sub={speakerName + (roster.members.length ? ' · ' + roster.members.length + ' 位成员' : '')}
            quiet={!roster.required}
            warn={(roster.required && !roster.calibrated) || s.speakerNeedsRetry}
            status={
              s.speakerSwitching ? '加载中' : s.speakerNeedsRetry ? '加载失败' :
                roster.calibrated ? '已启用' : roster.required ? '待校准' : '未登记'
            }
          />
          <ServiceRow
            icon={autoCapture ? Radio : EarOff}
            label="免唤醒自动收录"
            sub={
              autoCapture
                ? `跟随麦克的模型 · 待整理 ${acBuffered} 句${acPending ? ` · ${acPending} 条待确认` : ''}`
                : '仅唤醒或追问时响应，平时闲聊不保存'
            }
            quiet={!autoCapture && acPending === 0}
            warn={acPending > 0}
            status={acPending > 0 ? `${autoCapture ? '已开启' : '已关闭'} · ${acPending} 待确认` : autoCapture ? '已开启' : '已关闭'}
            href={onPhone ? undefined : '#auto-capture'}
          />
          <ServiceRow
            icon={Database}
            label="家庭记忆与协同"
            sub="home-mcp + 标准 SuperAgent"
            status={s.ov === false ? '待核对' : '已就绪'}
            warn={s.ov === false}
          />
        </section>
      </div>
      {!onPhone && <Timers />}
      <h2 className="section-title">快捷操作</h2>
      <div className="actions">
        {actions.map(([Icon, name, text, action, tint]) => (
          <button key={name} className="card action" disabled={!!s.speakerSwitching} onClick={action}>
            <span className={'tile ' + tint}>
              <Icon size={25} strokeWidth={1.75} />
            </span>
            <span className="action-label">
              <strong>{name}</strong>
              <small>{text}</small>
            </span>
            <ArrowRight size={19} />
          </button>
        ))}
      </div>
    </>
  )
}

function Family({ s, open, send, pending }: Props) {
  const roster = s.roster,
    members = s.individualMembers ?? roster.members.map((m) => ({ ...m, ready: true })),
    missing = members.filter((m) => !m.ready),
    busy = pending || isBusy(s),
    disabled = busy || !!s.speakerNeedsRetry
  return (
    <>
      <Head title="声纹设置" copy="声纹仅用于个性化称呼与归属识别，未识别时同样照常响应客厅提问">
        <div className="flex flex-wrap gap-2.5">
          {!onPhone && <a className="btn secondary" href="#members"><MessageCircle size={17} />成员档案与实例</a>}
          <button className="btn primary" disabled={disabled} onClick={() => open({ kind: 'setup' })}>
            <Plus size={17} />
            登记声纹
          </button>
        </div>
      </Head>
      <div className="split">
        <section className="card panel">
          <div className="panel-top">
            <h2>
              成员名单 <span className="count">{members.length}/4</span>
            </h2>
            <button
              className="btn secondary small"
              disabled={!(s.testReady ?? roster.calibrated) || disabled || !s.mic.online}
              onClick={() => send('voice.test', { prepare: true })}
            >
              <Mic size={16} />
              测试认人
            </button>
          </div>
          <div className="mt-4 flex flex-wrap items-center justify-between gap-2" aria-label="声纹模型">
            <span className="light flex items-center gap-2"><ScanFace size={17} />{speakerName}</span>
            {s.speakerNeedsRetry && !s.speakerSwitching ? (
              <button className="btn secondary small" disabled={busy} onClick={() => send('speaker.retry')}>
                <RotateCcw size={15} />重新加载
              </button>
            ) : (
              <Badge quiet={!roster.calibrated}>
                {s.speakerSwitching ? '加载中' : roster.calibrated ? '已校准' : members.length ? '待校准' : '未登记'}
              </Badge>
            )}
          </div>
          {(s.speakerError || roster.error) && <p className="warnline" role="alert">{s.speakerError || roster.error}</p>}
          {roster.required && !roster.calibrated && !s.speakerSwitching && !s.speakerNeedsRetry && (
            <p className="warnline" role="status">
              声纹尚未完成全员校准，未认出时仍按「家人」照常响应。{members.length === 1 && s.testReady && '现在可以测试本人声纹。'}
              请完成至少 2 人的登记和校准以区分说话人。
            </p>
          )}
          {!!missing.length && (
            <p className="hint mt-3 wrap-anywhere">
              待补录的成员有{missing.map((m) => m.name).join('、')}，可分别到场录制。
              {roster.calibrated && !!roster.pending?.length && '待应用的成员暂不参与日常识别，其他已校准成员可继续使用。'}
            </p>
          )}
          {!members.length ? (
            <div className="empty">
              <div className="printed">
                <Fingerprint size={59} strokeWidth={1.3} />
              </div>
              <h3>还没有登记声纹</h3>
              <p>先登记一位家人，其他人下次再录。</p>
              <button className="btn secondary" disabled={disabled} onClick={() => open({ kind: 'setup' })}>
                开始登记 <ArrowRight size={16} />
              </button>
            </div>
          ) : (
            members.map((member) => (
              <div key={member.id} className="member-row">
                <div className="avatar">{member.id}</div>
                <div className="min-w-0 flex-1">
                  <strong className="wrap-anywhere">{member.name}</strong>
                  <small className="wrap-anywhere">{memberStatus(s, member)}</small>
                </div>
                <button
                  className="icon"
                  title="修改显示名"
                  aria-label={'修改显示名 ' + member.name}
                  disabled={disabled}
                  onClick={() => open({ kind: 'rename', member })}
                >
                  <Pencil size={17} />
                </button>
                <button
                  className="btn secondary small"
                  disabled={disabled}
                  onClick={() => open({ kind: 'setup', member })}
                >
                  <RotateCcw size={15} />
                  {member.ready ? '重录' : '补录'}
                </button>
                <button
                  className="icon danger"
                  title="撤销声纹"
                  aria-label={'撤销声纹 ' + member.name}
                  disabled={busy}
                  onClick={() => open({ kind: 'forget', member })}
                >
                  <Trash2 size={17} />
                </button>
              </div>
            ))
          )}
        </section>
        <aside className="aside card panel">
          <span className="tile mint">
            <ShieldCheck size={24} />
          </span>
          <h2>声纹与隐私</h2>
          <p>
            {s.autoCapture
              ? '免唤醒自动收录已开启。后台整理跟随麦克的模型，未认出声纹的发言也会按「家人」处理。'
              : '免唤醒自动收录当前已关闭，平时未唤醒的客厅闲聊不会写入家庭记忆。'}
          </p>
          <p className="mt-3">
            声纹仅用于个性化称呼、记录归属和本人微信投递；未认出时仍按「家人」照常响应。
          </p>
          <hr />
          <p>登记、补录和重录都只需要本人到场。Mac 会保存声纹和 3 句校准语音的特征，方便以后自动校准。原始录音不会保存。</p>
          <p className="mt-3">登记和测试期间暂停客厅唤醒与监听。测试结果只在本轮显示。</p>
        </aside>
      </div>
    </>
  )
}

function Speech({ s, open, pending }: Props) {
  const busy = isBusy(s) || pending
  return (
    <>
      <Head title="语音识别" copy="切换本机模型，使用客厅麦克风测试转写">
        <button className="btn primary" disabled={busy} onClick={() => open({ kind: 'test' })}>
          <Mic size={17} />
          转写测试
        </button>
      </Head>
      <div className="split">
        <section className="card panel">
          <div className="panel-top">
            <h2>转写模型</h2>
            <span className="light">{s.models.filter((m) => m.available).length} 个可用</span>
          </div>
          {s.models.map((model) => {
            const active = model.id === s.model,
              loading = s.switching === model.id
            return (
              <div className="model-row" key={model.id}>
                <span className={'tile ' + (active ? 'mint' : 'neutral')}>
                  <AudioLines size={23} />
                </span>
                <div className="min-w-0 flex-1">
                  <strong>{model.name}</strong>
                  <small>
                    {model.backend === 'mlx' ? 'Apple MLX' : 'FunASR · CPU'}
                    {!model.available ? ' · 本机权重不完整' : ''}
                  </small>
                </div>
                {active ? (
                  <Badge>使用中</Badge>
                ) : loading ? (
                  <LoaderCircle size={22} className="animate-spin" />
                ) : (
                  <button
                    disabled={busy || !model.available}
                    className="btn secondary small"
                    onClick={() => open({ kind: 'switch', model })}
                  >
                    {model.available ? '切换' : '未就绪'}
                  </button>
                )}
              </div>
            )
          })}
          {s.modelError && <p className="warnline">{s.modelError}</p>}
        </section>
        <aside className="card panel aside">
          <span className="tile sand">
            <Activity size={24} />
          </span>
          <h2>运行详情</h2>
          <div className="stat">
            <span>最近转写耗时</span>
            <strong>{s.latency === null ? '暂无' : s.latency + ' ms'}</strong>
          </div>
          <div className="stat">
            <span>语音分句</span>
            <strong>Silero VAD</strong>
          </div>
          <div className="stat">
            <span>声音来源</span>
            <strong>{s.mic.source === 'mac' ? (s.mic.device || 'Mac 本机麦克风') : '客厅麦克风'}</strong>
          </div>
          <div className="stat">
            <span>免唤醒自动收录</span>
            <strong>
              {s.autoCapture
                ? `已开启（缓冲 ${s.autoCaptureSummary?.buffered ?? 0} 句）`
                : '已关闭'}
            </strong>
          </div>
          <hr />
          <p>模型在本机运行。切换时会短暂停止转写，新模型加载失败时会保留原模型。</p>
        </aside>
      </div>
      {!onPhone && <HotwordsPanel />}
      {s.capture && (
        <CaptureReport
          stats={s.capture}
          wakes={s.recentWakes}
          autoCapture={!!s.autoCapture}
          autoCaptureSummary={s.autoCaptureSummary}
        />
      )}
    </>
  )
}

function VoiceWizard({ s, pending, send, close, open }: Props & { close: () => void }) {
  const v = s.voice!,
    name = v.members.find((m) => m.id === v.member)?.name
  // Undefined requires a choice. Null explicitly requests an unscored test.
  const [expected, setExpected] = useState<string | null | undefined>(v.phase === 'result' ? v.expected : undefined)
  const titles = {
    consent: '确认登记',
    recording: '采集声纹',
    calibration_ready: '准备校准',
    calibrating: '声纹校准',
    review: '校准完成',
    test_ready: '测试认人',
    testing: '测试认人',
    result: '识别结果',
  }
  const actions: Partial<Record<typeof v.phase, string>> = {
    consent: '本人同意，继续',
    calibration_ready: '开始校准',
    review: v.individual ? undefined : '测试认人',
    test_ready: '开始测试',
    result: '再试一次',
  }
  const recording = ['recording', 'calibrating', 'testing'].includes(v.phase)
  const canExit = v.trial || v.saved || (v.phase === 'consent' && v.members[0]?.id === v.member)
  const leave = () => (canExit ? close() : open({ kind: 'cancel' }))
  const choosingSpeaker = v.phase === 'test_ready' || v.phase === 'result' || (v.phase === 'review' && !v.individual)
  return (
    <Modal title={titles[v.phase]} model={speakerName} close={leave} wide>
      {v.member && (
        <div className="steps">
          {v.members.map((m) => (
            <span className={m.id === v.member ? 'selected' : ''} key={m.id}>
              <span>{m.id}</span>
              {m.name}
            </span>
          ))}
        </div>
      )}
      {v.phase === 'consent' && (
        <>
          <h3>{name}，准备好了吗？</h3>
          <p>{v.prompt}</p>
          <p className="hint">
            {v.redo && v.redo !== v.member
              ? '保留原声纹，只需读 3 句校准。'
              : '请独自朗读，句间停 2 秒。累计 60 秒有效人声并收齐至少 6 句后，再读 3 句校准。'}
          </p>
        </>
      )}
      {v.phase === 'recording' && (
        <>
          <div className="flex justify-between gap-4">
            <strong>{Math.floor(v.seconds)} / 60 秒</strong>
            <span className="light">已采纳 {v.count} 句</span>
          </div>
          <progress value={v.seconds} max="60" />
        </>
      )}
      {['calibration_ready', 'calibrating'].includes(v.phase) && (
        <strong>校准句 {v.calibration + 1} / 3</strong>
      )}
      {(recording || v.phase === 'calibration_ready') && (
        <div className="reading">
          {v.phase === 'testing' ? <TestPrompt voice={v} /> : <h3>{v.prompt}</h3>}
          {recording && <Meter levels={s.mic.levels} compact />}
          <small>
            {s.processing
              ? '正在识别…'
              : !recording
                ? '按下方按钮后再朗读'
                : v.phase === 'recording'
                  ? '请自然朗读，进度更新后再读下一句'
                  : '请开始说话，读完后稍作停顿'}
          </small>
        </div>
      )}
      {v.phase === 'review' && (
        <div className="review">
          <CheckCircle2 size={44} />
          <h3>{v.members.length === 1 ? '已完成本人的 3 句校准' : '已完成全组校准'}</h3>
          {v.members.map((m) => <p key={m.id}>{m.name} · 通过 {v.hits[m.id]}/3 句</p>)}
          {v.trial && v.members.length === 1 && <p>本轮只能验证声音是否像本人。结束后清空试读结果。</p>}
        </div>
      )}
      {v.phase === 'test_ready' && (
        <p>
          {v.members.length === 1 && '本轮只有 1 位成员，只能验证声音是否像本人。'}
          选择说话人后读一句话，或选「不计分」只看识别结果。
          测试期间暂停客厅唤醒与监听，结束后清空结果。
        </p>
      )}
      {v.result && <TestReport voice={v} />}
      {choosingSpeaker && (
        <SpeakerPicker
          members={v.members}
          selected={expected}
          onSelect={setExpected}
          next={v.phase === 'result'}
          disabled={pending}
        />
      )}
      {v.notice && <p className="warnline">{v.notice}</p>}
      {!s.mic.online && <p className="warnline">麦克风已断开，等待设备重新连接。</p>}
      {v.canSave && (
        <p>
          {v.individual ? '仅保存本人的声纹，其他成员无需到场。保存后可点「测试认人」。' :
            '确认保存会替换整组声纹档案。'}
          Mac 会保存显示名、声纹和 3 句校准语音的特征，供以后自动校准，不保存录音。
        </p>
      )}
      <div className="modal-actions">
        <button className="btn secondary" onClick={leave}>
          {canExit ? '结束' : '取消登记'}
        </button>
        {actions[v.phase] && (
          <button
            className={'btn ' + (v.canSave ? 'secondary' : 'primary')}
            disabled={pending || !s.mic.online || s.processing || (choosingSpeaker && expected === undefined)}
            onClick={() => send('voice.advance', choosingSpeaker ? { expected } : {})}
          >
            {actions[v.phase]}
          </button>
        )}
        {v.canSave && (
          <button className="btn primary" disabled={pending} onClick={() => send('voice.save')}>
            确认保存
          </button>
        )}
      </div>
    </Modal>
  )
}

function TestDialog({ s, send, pending, close }: Props & { close: () => void }) {
  const started = s.mode === 'transcribe' && s.mine
  return (
    <Modal title="转写测试" close={close} wide>
      <div className="test-hero">
        <div className="flex justify-between gap-2">
          <strong>{s.mic.source === 'mac' ? (s.mic.device || 'Mac 麦克风') : '客厅麦克风'}</strong>
          <span>{started ? s.remaining + ' 秒' : s.mic.online ? '已连接' : '离线'}</span>
        </div>
        <Meter levels={s.mic.levels} compact />
        <span>{activeModel(s)}</span>
      </div>
      {started ? (
        <div className="transcripts" aria-live="polite">
          {!s.entries.length && (
            <div className="waiting">
              {!s.mic.online
                ? '等待麦克风连接'
                : s.processing
                  ? '正在转写…'
                  : '请对客厅麦克风说话，停顿后显示文字。'}
            </div>
          )}
          {s.entries.map((entry, i) => (
            <div key={i}>
              <small>
                {entry.time} · {entry.latency} ms
              </small>
              <p>{entry.text}</p>
            </div>
          ))}
        </div>
      ) : (
        <p>
          点击开始后再说话。测试持续 60 秒，句末显示文字和耗时，期间暂停客厅唤醒与监听。测试内容不会写入家庭记忆。
        </p>
      )}
      {started && (
        <p className="privacy">
          <LockKeyhole size={14} />
          仅本窗口可见，结束时清空。
        </p>
      )}
      <button
        className={'btn full ' + (started ? 'secondary' : 'primary')}
        disabled={pending || (!started && (!s.mic.online || isBusy(s)))}
        onClick={() => (started ? close() : send('transcribe.start'))}
      >
        {started ? (
          <>
            <Square size={16} />
            结束测试
          </>
        ) : (
          <>
            <Mic size={17} />
            {s.mic.online ? '开始测试' : '等待麦克风连接'}
          </>
        )}
      </button>
    </Modal>
  )
}

function OtherDialog({ d, send, pending, close }: Props & { d: Dialog; close: () => void }) {
  const [name, setName] = useState(d.member?.name ?? '')
  const map = {
    help: [
      '关于家庭管理',
      '声音来自客厅的 ReSpeaker 麦克风，由 Mac 在本地处理。免唤醒自动收录默认关闭，仅在唤醒或追问时响应。暂停监听时不再转写或响应唤醒，麦克风仍有供电。如需物理静音，请断开设备电源。',
      '知道了',
      '',
    ],
    cancel: [
      '结束本次登记？',
      '未保存的声纹和校准进度会被清空，原有成员名单保持不变。',
      '确认结束',
      'cancel',
    ],
    forget: [
      '撤销 ' + d.member?.name + ' 的声纹？',
      '将删除这位成员的声纹、校准特征和显示名。撤销后需重新校准才能区分说话人，不影响客厅正常唤醒与已保存记忆。',
      '确认撤销',
      'voice.forget',
    ],
    rename: ['修改显示名', '仅修改 Mac 上的成员显示名。', '保存', 'voice.rename'],
    switch: [
      '切换转写模型？',
      '将使用 ' + d.model?.name + '。加载时暂时停止转写，成功后自动保存选择，失败则保留原模型。',
      '确认切换',
      'model.switch',
    ],
    phone: [],
    setup: [],
    test: [],
  }
  const [title, copy, label, action] = map[d.kind]
  const confirm = async () => {
    const payload =
      d.kind === 'switch'
        ? { id: d.model?.id }
        : { id: d.member?.id, name: name.trim() }
    if (!action || (await send(action, payload))) close()
  }
  return (
    <Modal title={title} close={close}>
      <p>{copy}</p>
      {d.kind === 'rename' && (
        <input
          maxLength={24}
          aria-label="显示名"
          autoFocus
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
      )}
      <div className="modal-actions">
        {d.kind === 'help' && !onPhone && (
          <a className="btn secondary" href="#guide" onClick={close}>
            查看配置说明
          </a>
        )}
        {action && (
          <button className="btn secondary" onClick={close}>
            取消
          </button>
        )}
        <button
          className={'btn ' + (d.kind === 'forget' ? 'destructive' : 'primary')}
          disabled={pending || (d.kind === 'rename' && !name.trim())}
          onClick={confirm}
        >
          {label}
        </button>
      </div>
    </Modal>
  )
}

function App() {
  const { state: s, send, error, pending, clearError, pair, logout, tab } = useLive()
  const [page, setPage] = useState<Page>(currentPage)
  const [d, open] = useState<Dialog | null>(null)
  const [slow, setSlow] = useState(false)
  const lastMode = useRef('normal')
  const [toast, setToast] = useState('')
  const go = (p: Page) => {
    location.hash = p
  }
  const close = () => {
    open(null)
    clearError()
  }
  const exit = () => {
    if (s?.mine) void send('cancel')
    close()
  }
  useEffect(() => {
    const hash = () => {
      if (!onPhone && location.hash === '#phone') {
        open({ kind: 'phone' })
        history.replaceState(null, '', location.pathname)
      }
      setPage(currentPage())
      window.scrollTo({ top: 0 })
    }
    window.addEventListener('hashchange', hash)
    return () => window.removeEventListener('hashchange', hash)
  }, [])
  useEffect(() => {
    if (s) {
      if (!onPhone && location.hash === '#phone') {
        open({ kind: 'phone' })
        history.replaceState(null, '', location.pathname)
      }
      setSlow(false)
      return
    }
    setSlow(false)
    open(null)
    const id = setTimeout(() => setSlow(true), 2500)
    return () => clearTimeout(id)
  }, [s === null])
  useEffect(() => {
    if (!s) return
    if (s.mode === 'normal' && lastMode.current !== 'normal') open(null)
    lastMode.current = s.mine ? s.mode : 'normal'
  }, [s?.mode, s?.mine])
  useLayoutEffect(() => {
    // A second window may have changed the roster during a confirmation.
    open((dialog) => dialog && ['setup', 'rename', 'forget'].includes(dialog.kind) ? null : dialog)
  }, [s?.speakerSwitching, JSON.stringify(s?.roster.members)])
  useEffect(() => {
    if (s?.notice) setToast(s.notice)
  }, [s?.notice])
  useEffect(() => {
    if (!toast) return
    const t = window.setTimeout(() => setToast(''), 4500)
    return () => clearTimeout(t)
  }, [toast])
  if (pair) return <PairPhone submit={pair} error={error} busy={pending} />
  const props = s ? { s, send, open, go, pending } : null
  const active = !!s?.mine || !!d
  const dialog =
    props &&
    s &&
    (d?.kind === 'cancel' ? (
      <OtherDialog {...props} d={d} close={close} />
    ) : s.mine && s.voice ? (
      <VoiceWizard {...props} close={exit} />
    ) : d?.kind === 'test' || (s.mine && s.mode === 'transcribe') ? (
      <TestDialog {...props} close={exit} />
    ) : d?.kind === 'phone' ? (
      <Modal title={onPhone ? '已连接到 Mac' : '手机访问'} close={close}>
        {logout ? <PhoneSession close={close} logout={logout} /> : <PhoneAccess close={close} />}
      </Modal>
    ) : d?.kind === 'setup' ? (
      <Modal title={d.member ? '重新采集声纹' : '登记声纹'} model={speakerName} close={close}>
        <RegistrationForm s={s} send={send} busy={pending || isBusy(s)} member={d.member} close={close} />
      </Modal>
    ) : d ? (
      <OtherDialog {...props} d={d} close={close} />
    ) : null)
  return (
    <>
      <header className="top">
        <div className="shell top-inner">
          <a className="logo" href="#home">
            <img src="/assets/brand.svg" width="38" height="38" alt="" />
            Home Agent
          </a>
          <nav className={onPhone ? undefined : 'has-qa'}>
            {nav.map(([p, name, Icon]) => (
              <a
                key={p}
                href={'#' + p}
                aria-current={
                  page === p || ((page === 'members' || page === 'auto-capture') && p === 'memory')
                    ? 'page'
                    : undefined
                }
              >
                <Icon size={18} />
                {name}
              </a>
            ))}
          </nav>
          <div className="top-tools">
            <button
              className={'phone-entry' + (onPhone || s?.phone === 'paired' || s?.phone === 'pairing' ? ' enabled' : '')}
              aria-label={onPhone ? '已连接' : '手机访问'}
              disabled={!s}
              onClick={() => open({ kind: 'phone' })}
            >
              {onPhone ? <Wifi size={16} /> : <Smartphone size={16} />}
              {onPhone ? '已连接' : s?.phone === 'paired' ? '手机已配对' : s?.phone === 'pairing' ? '配对中' : '手机访问'}
            </button>
            {!onPhone && (
              <a
                className="guide-entry"
                href="#guide"
                aria-label="配置说明"
                title="配置与使用说明"
                aria-current={page === 'guide' ? 'page' : undefined}
              >
                <BookMarked size={17} />
                <span className="guide-entry-label">配置说明</span>
              </a>
            )}
            <button aria-label="帮助" disabled={!s} onClick={() => open({ kind: 'help' })}>
              <CircleHelp size={20} />
            </button>
          </div>
        </div>
      </header>
      <main className="shell">
        {!props || !s ? (
          <div className="connect">
            <LoaderCircle className="animate-spin" size={32} />
            <h2>{slow ? '正在重新连接 Mac' : '正在连接 Mac'}</h2>
            {slow && <p>{onPhone ? '请确认手机与 Mac 连接同一个 Wi-Fi，且 Mac 仍开启手机访问。' : '请确认 Mac 上的 Home Agent 服务正在运行。'}</p>}
          </div>
        ) : (
          <>
            {s.mode !== 'normal' && !s.mine && (
              <div className="banner">
                <Info size={17} />
                另一个窗口正在{s.mode === 'voice' ? '操作声纹' : '测试转写'}，客厅唤醒与监听暂停。
              </div>
            )}
            {s.switching && (
              <div className="banner">
                <LoaderCircle size={18} className="animate-spin" />
                正在加载 {s.models.find((m) => m.id === s.switching)?.name}，暂时停止转写。
              </div>
            )}
            {s.speakerSwitching && (
              <div className="banner" role="status">
                <LoaderCircle size={18} className="animate-spin" />
                正在加载 {speakerName}，暂时停止转写。
              </div>
            )}
            {page === 'home' ? (
              <Home {...props} />
            ) : page === 'memory' || page === 'members' || page === 'auto-capture' ? (
              <Household
                initialTab={
                  page === 'members' ? 'members' : page === 'auto-capture' && !onPhone ? 'auto-capture' : 'lists'
                }
              />
            ) : page === 'family' ? (
              <Family {...props} />
            ) : page === 'qa-model' && !onPhone ? (
              <QaModel />
            ) : page === 'plugins' && !onPhone ? (
              <Suspense fallback={<p>正在读取插件设置…</p>}><Plugins /></Suspense>
            ) : page === 'guide' ? (
              <ConfigGuide />
            ) : (
              <Speech {...props} />
            )}
            <footer>
              <LockKeyhole size={14} />
              {onPhone ? 'Mac 本地处理' : page === 'qa-model' || page === 'plugins' ? '仅限 Mac 本机设置' : '本机处理'} <span /> 音频不保存
              {!onPhone && (
                <>
                  {' '}<span />{' '}
                  <a className="footer-link" href="#guide">配置与使用说明</a>
                </>
              )}
            </footer>
          </>
        )}
      </main>
      {!active && (error || toast) && (
        <div className="toast" role="alert">
          {error || toast}
        </div>
      )}
      <Feedback.Provider value={error || toast}>{dialog}</Feedback.Provider>
    </>
  )
}
createRoot(document.getElementById('root')!).render(<App />)
