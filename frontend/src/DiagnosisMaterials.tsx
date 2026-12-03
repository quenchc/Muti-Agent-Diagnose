import { Alert, Button, Select } from 'antd';
import { useRef, useState } from 'react';
import { errorMessage } from './api';
import { uploadMaterial } from './diagnosis-api';
import type { Material, ProjectChoice } from './diagnosis-api';

export function MaterialPicker({ accountId, available, attached, projects, disabled, onChange }: {
  accountId: string; available: Material[]; attached: Material[]; projects: ProjectChoice[];
  disabled?: boolean; onChange: (ids: string[]) => Promise<boolean>;
}) {
  const [project, setProject] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const fileInput = useRef<HTMLInputElement>(null);
  const selected = attached.map(({ id }) => id);
  const options = [...new Map([...available, ...attached].map((entry) => [entry.id, entry])).values()];
  const selectedProject = projects.some(({ code }) => code === project) ? project : projects[0]?.code;

  async function addFile(file: File) {
    if (!selectedProject) return;
    setBusy(true);
    setError('');
    try {
      const uploaded = await uploadMaterial(accountId, selectedProject, file);
      await onChange([...selected, uploaded.id]);
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  }

  return <div className="intake-materials">
    {error && <Alert type="error" showIcon title={error} />}
    {!disabled && <>
      <Select aria-label="关联附件版本" mode="multiple" maxCount={10} value={selected}
        onChange={(ids) => void onChange(ids)} disabled={busy}
        placeholder="关联有权使用的附件版本"
        options={options.map(({ id, filename, version_no }) => ({ value: id, label: `${filename} · v${version_no}` }))} />
      <div className="intake-actions">
        <Select aria-label="附件所属项目" value={selectedProject} onChange={setProject}
          options={projects.map(({ code, name }) => ({ value: code, label: name }))} disabled={busy} />
        <input ref={fileInput} type="file" hidden accept=".pdf,.docx,.xlsx,.csv,.txt,.md,.png,.jpg,.jpeg"
          onChange={(event) => {
            const file = event.target.files?.[0];
            event.target.value = '';
            if (file) void addFile(file);
          }} />
        <Button loading={busy} disabled={!selectedProject || selected.length >= 10}
          onClick={() => fileInput.current?.click()}>上传附件</Button>
      </div>
    </>}
    {attached.length > 0 && <ul>
      {attached.map(({ id, filename, version_no, download_url }) => <li key={id}>
        <a href={download_url}>{filename} · v{version_no}</a> <span className="muted">用户提供材料</span>
      </li>)}
    </ul>}
  </div>;
}
