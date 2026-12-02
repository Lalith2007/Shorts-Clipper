import { useEffect, useId, useState } from 'react';
import { getApiUrl } from '../config';

export default function BrandingPreferences({ csrfToken }) {
    const id = useId();
    const [settings, setSettings] = useState(null);
    const [notice, setNotice] = useState('');
    const [busy, setBusy] = useState(false);
    const [light, setLight] = useState(false);
    useEffect(() => {
        const controller = new AbortController();
        fetch(getApiUrl('/api/branding'), { signal: controller.signal })
            .then(async response => {
                const data = await response.json();
                if (!response.ok) throw new Error(data.detail || 'Branding preferences unavailable');
                setSettings(data.settings);
            }).catch(error => { if (error.name !== 'AbortError') setNotice(error.message); });
        return () => controller.abort();
    }, []);
    const change = (key, value) => {
        setSettings(previous => ({ ...previous, [key]: value }));
        setNotice('Unsaved. Save before generating; existing Shorts will not change.');
    };
    const save = async () => {
        setBusy(true);
        try {
            const response = await fetch(getApiUrl('/api/branding'), { method: 'PUT',
                headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken }, body: JSON.stringify(settings) });
            const data = await response.json();
            if (!response.ok) throw new Error(data.detail || 'Could not save branding');
            setSettings(data.settings);
            setNotice('Saved for new jobs only. Sources and existing Shorts are unchanged.');
        } catch (error) { setNotice(error.message); }
        finally { setBusy(false); }
    };
    return <details className="mt-4 border border-white/10 rounded-xl p-3 text-sm text-left">
        <summary className="cursor-pointer">Branding for new Shorts</summary>
        <p className="mt-2 text-xs text-zinc-400">Actual logo, original colors and background preserved. Default 8% opacity. No added rectangle. Check placement against faces, hooks and subtitles; choose the other upper corner if needed.</p>
        {settings && <fieldset disabled={busy} className="space-y-3 mt-3">
            <label className="flex gap-2"><input type="checkbox" checked={settings.enabled} onChange={e => change('enabled', e.target.checked)} />Enable for new Shorts</label>
            <label className="block" htmlFor={`${id}-opacity`}>Opacity: {Math.round(settings.opacity * 100)}%</label>
            <input id={`${id}-opacity`} aria-label="Branding opacity" type="range" min="3" max="20" value={Math.round(settings.opacity * 100)} onChange={e => change('opacity', Number(e.target.value) / 100)} />
            <label className="block" htmlFor={`${id}-size`}>Logo size: {settings.size}px at 1080-wide output</label>
            <input id={`${id}-size`} aria-label="Branding logo size" type="range" min="30" max="100" value={settings.size} onChange={e => change('size', Number(e.target.value))} />
            <label className="block" htmlFor={`${id}-position`}>Safe upper corner</label>
            <select id={`${id}-position`} value={settings.position} onChange={e => change('position', e.target.value)} className="input-field"><option value="top-left">Upper left</option><option value="top-right">Upper right</option></select>
            <label className="block" htmlFor={`${id}-text`}>Brand text</label>
            <input id={`${id}-text`} value={settings.text} maxLength={40} onChange={e => change('text', e.target.value)} className="input-field" />
            <label className="flex gap-2"><input type="checkbox" checked={light} onChange={e => setLight(e.target.checked)} />Preview on light background</label>
            <div aria-label="Live branding preview" className="relative mx-auto w-[216px] h-[384px] overflow-hidden rounded-lg" style={{ background: light ? '#eee' : '#202632' }}>
                {settings.enabled && <div aria-hidden="true" style={{ position: 'absolute', top: '5.5%', left: settings.position === 'top-left' ? '5%' : undefined,
                    right: settings.position === 'top-right' ? '5%' : undefined, opacity: settings.opacity, color: 'white', font: '4.8px Arial', lineHeight: 1 }}>
                    <img alt="" src={getApiUrl('/api/branding/logo')} style={{ width: settings.size / 5, height: settings.size / 5, display: 'block' }} />
                    <div style={{ marginTop: 1.2 }}>{settings.text}</div>
                </div>}
            </div>
            <button type="button" disabled={!csrfToken || busy} onClick={save} className="btn-secondary">{busy ? 'Saving…' : 'Save branding preferences'}</button>
        </fieldset>}
        <p role="status" className="mt-2 text-xs text-zinc-400">{notice}</p>
    </details>;
}
