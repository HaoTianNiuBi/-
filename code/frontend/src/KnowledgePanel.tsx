import { useEffect, useRef, useState } from "react";
import type { ChangeEvent, FormEvent } from "react";
import { App as AntApp, Button, Checkbox, Input, Modal, Select } from "antd";
import { ArrowRightOutlined, FileTextOutlined, FolderOpenOutlined, GlobalOutlined, MessageOutlined, PlusOutlined, TrophyOutlined } from "@ant-design/icons";
import { knowledgeDownload, previewKnowledgeFile, readKnowledge, readKnowledgeFile, removeKnowledgeFile,
  saveKnowledgeSchool, updateKnowledgeFile, uploadKnowledgeFile } from "./api";
import type { KnowledgeExtraction, KnowledgeFile, KnowledgeFileDetail, KnowledgeKind, KnowledgeLibrary, KnowledgeSchool } from "./api";
import type { Library } from "./store";

const kinds: Record<KnowledgeKind, string> = { notice: "竞赛通知", award: "获奖证书", other: "其他资料" };
const emptySchool = { name: "", url: "" };
const maxUploadBytes = 8 * 1024 * 1024;
const maxReadableChars = 60000;
const acceptedFiles = ".pdf,.docx,.txt,.md,.png,.jpg,.jpeg,.webp";
const dateFormat = new Intl.DateTimeFormat("zh-CN");

const kindOptions = (Object.keys(kinds) as KnowledgeKind[]).map((value) => ({ value, label: kinds[value] }));

function encodeFile(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result !== "string" || !reader.result.includes(",")) reject(new Error("文件读取失败"));
      else resolve(reader.result.slice(reader.result.indexOf(",") + 1));
    };
    reader.onerror = () => reject(new Error("文件读取失败"));
    reader.readAsDataURL(file);
  });
}

function FileKindSelect({ value, onChange, disabled }: {
  value: KnowledgeKind; onChange: (kind: KnowledgeKind) => void; disabled: boolean;
}) {
  return <label className="knowledge-field"><span>资料类别</span>
    <Select<KnowledgeKind> aria-label="资料类别" value={value} disabled={disabled} onChange={onChange} options={kindOptions} />
  </label>;
}

function KnowledgeUpload({ library, onClose, onSaved }: {
  library: string; onClose: () => void; onSaved: (file: KnowledgeFile) => void;
}) {
  const [file, setFile] = useState<File>();
  const [title, setTitle] = useState("");
  const [kind, setKind] = useState<KnowledgeKind>("notice");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  function selectFile(event: ChangeEvent<HTMLInputElement>) {
    const nextFile = event.target.files?.item(0);
    setFile(undefined);
    setError("");
    if (!nextFile) return;
    if (nextFile.size === 0 || nextFile.size > maxUploadBytes) {
      setError("请选择大于 0 且不超过 8 MB 的文件。");
      event.target.value = "";
      return;
    }
    setFile(nextFile);
    setTitle(nextFile.name.replace(/\.[^.]+$/, "").slice(0, 160));
    setKind(/获奖|证书|奖状/.test(nextFile.name) ? "award" : "notice");
  }

  async function upload(event: FormEvent) {
    event.preventDefault();
    if (!file || saving) return;
    setSaving(true);
    setError("");
    try {
      const content = await encodeFile(file);
      const saved = await uploadKnowledgeFile(library, { content, filename: file.name, title: title.trim(), kind });
      onSaved(saved);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "上传失败，请重试。");
      setSaving(false);
    }
  }

  return <Modal title="上传资料" rootClassName="planning-modal knowledge-modal" centered open onCancel={onClose}
    destroyOnHidden footer={null} closable={!saving} mask={{ closable: !saving }} keyboard={!saving}>
    <form className="knowledge-form" onSubmit={upload}>
      <label className="knowledge-field"><span>文件</span>
        <input type="file" accept={acceptedFiles} disabled={saving} onChange={selectFile} />
      </label>
      <p className="knowledge-hint" role="status">{saving ? "正在上传和识别，多页扫描件需要一些时间。" : "PDF、DOCX、TXT、Markdown 或图片，最大 8 MB。"}</p>
      <label className="knowledge-field"><span>标题</span>
        <Input value={title} onChange={(event) => setTitle(event.target.value)} disabled={saving} maxLength={160} />
      </label>
      <FileKindSelect value={kind} onChange={setKind} disabled={saving} />
      {error && <p className="knowledge-error" role="alert">{error}</p>}
      <div className="knowledge-actions">
        <Button onClick={onClose} disabled={saving}>取消</Button>
        <Button className="knowledge-main-action" htmlType="submit" loading={saving} disabled={!file || !title.trim()}>上传</Button>
      </div>
    </form>
  </Modal>;
}

function KnowledgeDetails({ library, identifier, onClose, onChanged }: {
  library: string; identifier: string; onClose: () => void; onChanged: () => void;
}) {
  const [attempt, setAttempt] = useState(0);
  const [file, setFile] = useState<KnowledgeFileDetail>();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [action, setAction] = useState<"save" | "delete" | "extract">();
  const extraction = useRef<AbortController | null>(null);
  const [preview, setPreview] = useState<KnowledgeExtraction>();
  const [confirmed, setConfirmed] = useState(false);
  const { modal, message } = AntApp.useApp();
  const current = preview ?? file;
  const overLimit = !!current && current.text.length > maxReadableChars &&
    Array.from(current.text).length > maxReadableChars;
  const partial = current?.status === "partial" || file?.status === "partial";
  const overwrite = Boolean(preview && file?.text.trim() && preview.text !== file.text);
  const needsConfirmation = partial || overwrite;
  const canSave = !overLimit && Boolean(file?.title.trim()) && (!needsConfirmation || confirmed) &&
    (!(partial || preview) || Boolean(current?.text.trim()));

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
    void readKnowledgeFile(library, identifier, controller.signal).then((data) => {
      if (!controller.signal.aborted) setFile(data);
    }).catch((failure) => {
      if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : "资料读取失败。");
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => {
      controller.abort();
      extraction.current?.abort();
    };
  }, [attempt, identifier, library]);

  async function recognize() {
    if (!file || action || preview) return;
    const controller = new AbortController();
    extraction.current = controller;
    setAction("extract");
    setError("");
    setConfirmed(false);
    try {
      const result = await previewKnowledgeFile(library, identifier, file.version, controller.signal);
      if (controller.signal.aborted) return;
      if (!result.text.trim()) {
        setError(result.warning || "未识别到文字，原内容已保留。请核对原件后补充。");
      } else {
        setPreview(result);
      }
    } catch (failure) {
      if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : "重新识别失败。");
    } finally {
      if (extraction.current === controller) {
        extraction.current = null;
        setAction(undefined);
      }
    }
  }

  function cancelPreview() {
    extraction.current?.abort();
    extraction.current = null;
    setAction(undefined);
    setPreview(undefined);
    setConfirmed(false);
    setError("");
  }

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!file || !current || action || !canSave) return;
    setAction("save");
    setError("");
    try {
      await updateKnowledgeFile(library, identifier, {
        title: file.title.trim(), kind: file.kind, text: current.text, version: file.version,
        confirmed: needsConfirmation && confirmed,
      });
      onChanged();
      onClose();
      message.success("资料已保存");
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "保存失败，请重试。");
      setAction(undefined);
    }
  }

  function confirmRemoval() {
    if (!file || action) return;
    modal.confirm({
      title: "删除这份资料？",
      content: `「${file.title}」的原件和可读内容会一起删除。`,
      okText: "删除资料", cancelText: "取消", okButtonProps: { danger: true },
      async onOk() {
        setAction("delete");
        setError("");
        try {
          await removeKnowledgeFile(library, identifier, file.version);
          onChanged();
          onClose();
          message.success("资料已删除");
        } catch (failure) {
          setError(failure instanceof Error ? failure.message : "删除失败，请重试。");
          setAction(undefined);
        }
      },
    });
  }

  return <Modal title="资料详情" rootClassName="planning-modal knowledge-modal" centered open
    onCancel={preview ? cancelPreview : onClose} destroyOnHidden footer={null}
    closable={!action} mask={{ closable: !action && !preview }} keyboard={!action} width={660}>
    {loading && <p role="status">正在读取资料…</p>}
    {error && <p className="knowledge-error" role="alert">{error}</p>}
    {!file && !loading && error && <Button onClick={() => setAttempt((value) => value + 1)}>重试</Button>}
    {file && current && <form className="knowledge-form" onSubmit={save}>
      <div className="knowledge-attachment"><span>{file.filename}</span>
        {!preview && /\.(pdf|png|jpe?g|webp)$/i.test(file.filename) &&
          <Button type="link" size="small" onClick={recognize} disabled={Boolean(action)} loading={action === "extract"}>
            重新识别
          </Button>}
        <a href={knowledgeDownload(library, identifier)} download={file.filename}>下载原件</a>
      </div>
      <label className="knowledge-field"><span>标题</span>
        <Input value={file.title} onChange={(event) => setFile({ ...file, title: event.target.value })}
          disabled={Boolean(action)} maxLength={160} required />
      </label>
      <FileKindSelect value={file.kind} onChange={(kind) => setFile({ ...file, kind })} disabled={Boolean(action)} />
      {current.warning && <p role="alert" className="knowledge-file-warning">{current.warning}</p>}
      <label className="knowledge-field"><span>{preview ? "重新识别预览 · 尚未保存" : "可读内容"}</span>
        <Input.TextArea rows={8} value={current.text} disabled={Boolean(action)} aria-invalid={overLimit}
          placeholder="填写文件里的关键文字，供 AI 在聊天中引用。"
          onChange={(event) => {
            const text = event.target.value;
            setConfirmed(false);
            if (preview) setPreview({ ...preview, text });
            else setFile({ ...file, text });
          }} />
      </label>
      {overLimit && <p role="alert" className="knowledge-error">可读内容超过 60,000 字，请精简或拆分后再保存。</p>}
      {action === "extract" ? <p role="status" className="knowledge-hint">正在从原件重新识别，完成后可预览。</p>
        : current.status === "needs_text" && !current.warning &&
          <p className="knowledge-hint">暂未读到文字，可以核对原件后补充。</p>}
      {current.status === "partial" &&
        <p className="knowledge-hint">只读到了部分内容。请核对原件，补齐后确认保存，聊天才会引用这份资料。</p>}
      {needsConfirmation && action !== "extract" &&
        <Checkbox checked={confirmed} disabled={Boolean(action) || !current.text.trim()}
          onChange={(event) => setConfirmed(event.target.checked)}>
          {overwrite ? "我已核对，保存时用新文字替换原内容和未保存的修改" : "我已核对可读内容，可以用于问答"}
        </Checkbox>}
      <div className="knowledge-actions knowledge-detail-actions">
        {action === "extract" ? <Button onClick={cancelPreview}>取消识别</Button> : <>
          {preview ? <Button onClick={cancelPreview} disabled={Boolean(action)}>取消预览，返回原文</Button> : <>
            <Button danger type="text" onClick={confirmRemoval} disabled={Boolean(action)}>删除资料</Button>
            <Button onClick={onClose} disabled={Boolean(action)}>取消</Button>
          </>}
          <Button className="knowledge-main-action" htmlType="submit" loading={action === "save"}
            disabled={action === "delete" || !canSave}>{preview ? "保存新文字" : "保存"}</Button>
        </>}
      </div>
    </form>}
  </Modal>;
}

function SchoolSettings({ school, library, initiallyOpen, onChanged }: {
  school: KnowledgeSchool; library: string; initiallyOpen?: boolean; onChanged: (school: KnowledgeSchool) => void;
}) {
  const [draft, setDraft] = useState<KnowledgeSchool>({ name: school.name ?? "", url: school.url ?? "" });
  const [saving, setSaving] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [error, setError] = useState("");
  const summary = useRef<HTMLElement>(null);
  useEffect(() => {
    if (initiallyOpen) summary.current?.focus();
  }, [initiallyOpen]);

  async function save(event: FormEvent) {
    event.preventDefault();
    if (saving) return;
    setSaving(true);
    setFeedback("");
    setError("");
    try {
      const submitted = { name: draft.name.trim(), url: draft.url.trim() };
      const saved = await saveKnowledgeSchool(library, submitted);
      setDraft(saved);
      onChanged(saved);
      setFeedback("学校信息已保存。");
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "学校信息保存失败。");
    } finally {
      setSaving(false);
    }
  }

  return <details className="knowledge-school" open={initiallyOpen}>
    <summary ref={summary}><GlobalOutlined aria-hidden="true" /> <span>学校信息</span>
      <span className="knowledge-school-summary">{school.name || school.url || "未设置"}</span>
    </summary>
    <form className="knowledge-form" onSubmit={save}>
      <div className="knowledge-school-fields">
        <label className="knowledge-field"><span>学校名称 · 用于回答个人问题</span>
          <Input value={draft.name} maxLength={100} onChange={(event) => setDraft({ ...draft, name: event.target.value })}
            disabled={saving} placeholder="例如 四川大学" />
        </label>
        <label className="knowledge-field"><span>官网链接 · 用于查找学校通知</span>
          <Input inputMode="url" value={draft.url} maxLength={500} onChange={(event) => setDraft({ ...draft, url: event.target.value })}
            disabled={saving} placeholder="https://www.example.edu.cn" />
        </label>
      </div>
      <div className="knowledge-actions knowledge-school-actions">
        {feedback && <span role="status">{feedback}</span>}
        {error && <span className="knowledge-error" role="alert">{error}</span>}
        <Button htmlType="submit" loading={saving} disabled={draft.name === (school.name ?? "") && draft.url === (school.url ?? "")}>
          保存学校信息
        </Button>
      </div>
    </form>
  </details>;
}

function KnowledgeLibraryView({ library, initialFile, initialSchool, revision, onChat, onChanged }: {
  library: Library; initialFile?: string; initialSchool?: boolean; revision: number; onChat: () => void; onChanged: () => void;
}) {
  const [data, setData] = useState<KnowledgeLibrary>();
  const [attempt, setAttempt] = useState(0);
  const [error, setError] = useState("");
  const [uploadOpen, setUploadOpen] = useState(false);
  const [selected, setSelected] = useState(initialFile);

  useEffect(() => {
    const controller = new AbortController();
    setError("");
    void readKnowledge(library, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      setData(result);
    }).catch((failure) => {
      if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : "资料列表读取失败。");
    });
    return () => controller.abort();
  }, [attempt, library, revision]);

  function refresh() {
    setAttempt((count) => count + 1);
    onChanged();
  }

  return <>
    {!!data && <div className="knowledge-content">
      <section aria-labelledby="knowledge-files-title" className="knowledge-files">
        <div className="knowledge-section-head">
          <h2 id="knowledge-files-title">我的资料</h2>
          <Button className="knowledge-main-action" icon={<PlusOutlined aria-hidden="true" />} onClick={() => setUploadOpen(true)}>上传资料</Button>
        </div>
        {data.files.length === 0 ? <div className="knowledge-empty knowledge-empty-shelf">
          <FolderOpenOutlined aria-hidden="true" />
          <p>上传竞赛通知或获奖证书，聊天时就可以引用。</p>
        </div> :
          <ul className="knowledge-file-list">
            {data.files.map((file) => <li key={file.id}>
              <button type="button" className="knowledge-file-row" onClick={() => setSelected(file.id)}>
                <span className={`knowledge-file-icon knowledge-file-icon--${file.kind}`}>
                  {file.kind === "award" ? <TrophyOutlined aria-hidden="true" /> : <FileTextOutlined aria-hidden="true" />}
                </span>
                <span className="knowledge-file-body"><strong>{file.title}</strong><span className="knowledge-file-meta">
                  <span>{kinds[file.kind]}</span>
                  {file.status === "needs_text" && <span className="knowledge-file-status">待补文字</span>}
                  {file.status === "partial" && <span className="knowledge-file-status">仅读取部分 · 待核对</span>}
                </span></span>
                <time dateTime={new Date(file.updated).toISOString()}>{dateFormat.format(file.updated)}</time>
                <ArrowRightOutlined aria-hidden="true" className="knowledge-file-open" />
              </button>
            </li>)}
          </ul>}
      </section>
      <div className="knowledge-tools">
        <SchoolSettings library={library.id} school={data.school ?? emptySchool} initiallyOpen={initialSchool}
          onChanged={(school) => {
            setData((current) => current ? { ...current, school } : current);
            onChanged();
          }} />
        <Button className="knowledge-chat-action" onClick={onChat} icon={<MessageOutlined aria-hidden="true" />}>
          在此库里聊天 <ArrowRightOutlined aria-hidden="true" />
        </Button>
      </div>
    </div>}
    {!data && !error && <p className="knowledge-empty" role="status">正在读取资料…</p>}
    {error && <div className="knowledge-load-error" role="alert"><p>{error}</p><Button onClick={refresh}>重试</Button></div>}
    {uploadOpen && <KnowledgeUpload library={library.id} onClose={() => setUploadOpen(false)} onSaved={(file) => {
      setUploadOpen(false);
      refresh();
      if (file.status !== "ready" || file.warning) setSelected(file.id);
    }} />}
    {selected && data && <KnowledgeDetails library={library.id} identifier={selected} key={selected}
      onClose={() => setSelected(undefined)} onChanged={refresh} />}
  </>;
}

export default function KnowledgePanel({ libraries, initialLibrary, initialFile, initialSchool, revision, onChat, onChanged }: {
  libraries: Library[]; initialLibrary: string | null; initialFile?: string; initialSchool?: boolean; revision: number;
  onChat: (library: string) => void; onChanged: () => void;
}) {
  const [libraryId, setLibraryId] = useState(initialLibrary ?? libraries[0]?.id);
  const heading = useRef<HTMLHeadingElement>(null);
  const library = libraries.find((item) => item.id === libraryId) ?? libraries[0];
  useEffect(() => heading.current?.focus({ preventScroll: true }), []);
  return <div className="knowledge-page">
    <header className="knowledge-page-header">
      <h1 ref={heading} tabIndex={-1}>个人知识库</h1>
      {library && <label className="knowledge-library-choice"><span>所属记忆库</span>
        <Select<string> aria-label="所属记忆库" value={library.id} onChange={setLibraryId}
          options={libraries.map((item) => ({ value: item.id, label: item.name }))} />
      </label>}
    </header>
    {library ? <KnowledgeLibraryView key={library.id} library={library} initialFile={library.id === initialLibrary ? initialFile : undefined}
      initialSchool={library.id === initialLibrary && initialSchool} revision={revision}
      onChat={() => onChat(library.id)} onChanged={onChanged} /> : <p className="knowledge-empty">先新建一个记忆库。</p>}
  </div>;
}
