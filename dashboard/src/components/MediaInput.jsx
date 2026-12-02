import React, { useState, useEffect } from 'react';
import { Youtube, Upload, FileVideo, X } from 'lucide-react';
import { getApiUrl } from '../config';
import BrandingPreferences from './BrandingPreferences';
import SourcePublishingConsent from './SourcePublishingConsent';
import SegmentedJobs, {segmentedRequest} from './SegmentedJobs';

export default function MediaInput({ onProcess, isProcessing, onOpen }) {
    const [youtubeUrlEnabled, setYoutubeUrlEnabled] = useState(true);
    const [segmentedEnabled, setSegmentedEnabled] = useState(false);
    const [mode, setMode] = useState('url'); // 'url' | 'file'
    const [url, setUrl] = useState('');
    const [file, setFile] = useState(null);
    const [acknowledged, setAcknowledged] = useState(false);
    const [autoAuthorization, setAutoAuthorization] = useState(null);
    const [qualityMode, setQualityMode] = useState('none');
    const [intelligentEditing, setIntelligentEditing] = useState(true);
    const [trimOverride, setTrimOverride] = useState(null);
    const polish = trimOverride ?? intelligentEditing;
    const [silence, setSilence] = useState('0.6');
    const [youtubeAuth, setYoutubeAuth] = useState('off');
    const [braveProfile, setBraveProfile] = useState('');
    const [braveAvailable, setBraveAvailable] = useState(false);
    const [csrfToken, setCsrfToken] = useState('');
    const [processingMode,setProcessingMode]=useState('ordinary'),[segmentTarget,setSegmentTarget]=useState(600),[overlap,setOverlap]=useState(60);
    const [source,setSource]=useState(null),[checking,setChecking]=useState(false),[segmentBusy,setSegmentBusy]=useState(false),[segmentError,setSegmentError]=useState(''),[segmentRefresh,setSegmentRefresh]=useState(0);
    const segmented=mode==='url' && processingMode==='segmented';
    useEffect(()=>{
        setSource(null);setChecking(false);
        if(!segmentedEnabled || mode!=='url' || youtubeAuth!=='off' || !/^https?:\/\/(?:[\w-]+\.)?youtube\.com\/(?:watch\?.*v=|(?:live|shorts|embed)\/)[\w-]{11}(?:[&?#/]|$)|^https?:\/\/youtu\.be\/[\w-]{11}(?:[&?#/]|$)/i.test(url.trim()))return;
        let active=true;
        const timer=setTimeout(async()=>{
            setChecking(true);
            try{const info=await segmentedRequest('/probe',{url:url.trim()});if(active)setSource(info);}
            catch{if(active)setSource({unavailable:true});}
            finally{if(active)setChecking(false);}
        },1000);
        return()=>{active=false;clearTimeout(timer);};
    },[mode,url,youtubeAuth,segmentedEnabled]);

    useEffect(() => {
        fetch(getApiUrl('/api/config'))
            .then((r) => r.ok ? r.json() : null)
            .then((cfg) => {
                setBraveAvailable(cfg?.youtubeBraveLocalEnabled === true);
                setSegmentedEnabled(cfg?.segmentedVodEnabled === true);
                setIntelligentEditing(cfg?.intelligentEditing !== false);
                setCsrfToken(cfg?.csrf_token || '');
                if (cfg && cfg.youtubeUrlEnabled === false) {
                    setYoutubeUrlEnabled(false);
                    setMode('file');
                }
            })
            .catch(() => {});
    }, []);

    const handleSubmit = async (e) => {
        e.preventDefault();
        if (!acknowledged) return;
        if (segmented) {
            if(segmentBusy || youtubeAuth!=='off')return;
            setSegmentBusy(true);setSegmentError('');
            try{await segmentedRequest('',{url:url.trim(),download_and_reuse_authorized:true,segment_seconds:segmentTarget,overlap_seconds:overlap});setSegmentRefresh(n=>n+1);}
            catch(e){setSegmentError(e.message);}
            finally{setSegmentBusy(false);}
        } else {
            const trim = {
                retentionSilence: polish && (trimOverride === true || Number(silence) !== 0.6) ? Number(silence) : undefined,
                skipRetention: !polish ? true : undefined,
            };
            if (mode === 'url' && url) {
                onProcess({ type: 'url', payload: url, acknowledged: true, qualityMode, youtubeAuth, braveProfile, autoAuthorization, ...trim });
            } else if (mode === 'file' && file) {
                onProcess({ type: 'file', payload: file, acknowledged: true, qualityMode, ...trim });
            }
        }
    };

    const handleDrop = (e) => {
        e.preventDefault();
        if (e.dataTransfer.files && e.dataTransfer.files[0]) {
            setFile(e.dataTransfer.files[0]);
            setMode('file');
        }
    };

    return (
        <div className="bg-surface border border-white/5 rounded-2xl p-6 animate-[fadeIn_0.6s_ease-out]">
            <div className="flex gap-4 mb-6 border-b border-white/5 pb-4">
                {youtubeUrlEnabled && (
                    <button
                        onClick={() => setMode('url')}
                        className={`flex items-center gap-2 pb-2 px-2 transition-all ${mode === 'url'
                            ? 'text-primary border-b-2 border-primary -mb-[17px]'
                            : 'text-zinc-400 hover:text-white'
                            }`}
                    >
                        <Youtube size={18} />
                        YouTube URL
                    </button>
                )}
                <button
                    onClick={() => setMode('file')}
                    className={`flex items-center gap-2 pb-2 px-2 transition-all ${mode === 'file'
                        ? 'text-primary border-b-2 border-primary -mb-[17px]'
                        : 'text-zinc-400 hover:text-white'
                        }`}
                >
                    <Upload size={18} />
                    Upload File
                </button>
            </div>

            <form onSubmit={handleSubmit}>
                {mode === 'url' ? (
                    <div className="space-y-4">
                        <label htmlFor="youtube-url" className="sr-only">YouTube video URL</label>
                        <input
                            id="youtube-url"
                            type="url"
                            value={url}
                            onChange={(e) => {setUrl(e.target.value); setAutoAuthorization(null); if(segmented)setAcknowledged(false);}}
                            placeholder="https://www.youtube.com/watch?v=..."
                            className="input-field"
                            required
                        />
                        {segmentedEnabled&&<div className="space-y-2">
                        <label htmlFor="source-processing-mode" className="block text-sm">Processing mode</label>
                        <select id="source-processing-mode" className="input-field" value={processingMode} onChange={e=>{setProcessingMode(e.target.value);setAcknowledged(false);setAutoAuthorization(null);setSegmentError('');}}>
                            <option value="ordinary">Ordinary video processing</option><option value="segmented">Process in segments — bounded downloads only</option>
                        </select>
                        {checking&&<p role="status" className="text-xs text-zinc-400">Checking source duration and livestream status (metadata only)…</p>}
                        {source?.recommend_segmented&&<p role="status" className="text-sm text-blue-200">{source.live_status==='was_live'?'Completed livestream':'Long video'}{source.duration?` · ${Math.round(source.duration/60)} min`:''}. Segmented processing recommended. {processingMode==='ordinary'?'Ordinary mode may download the full video.':''}</p>}
                        {source?.unavailable&&<p className="text-xs text-zinc-400">Could not detect duration. You can still choose a mode manually.</p>}
                        {segmented&&<div className="space-y-2 text-sm">
                            <div className="grid grid-cols-2 gap-3"><label>Target window (seconds)<input type="number" className="input-field" min="120" max="1200" required value={segmentTarget} onChange={e=>setSegmentTarget(Number(e.target.value))}/></label>
                            <label>Overlap (seconds)<input type="number" className="input-field" min="30" max="120" required value={overlap} onChange={e=>setOverlap(Number(e.target.value))}/></label></div>
                            <p className="text-zinc-400">One window at a time; adapts to native bitrate, disk space and highlight boundaries. If bounded retrieval is unsupported, the job stops. Gemini analyzes the transcript and sampled frames and may incur charges. Finished packs still need batch approval.</p>
                            {youtubeAuth!=='off'&&<p className="text-amber-200">Segmented mode currently requires a source accessible with YouTube Authentication Off.</p>}
                        </div>}
                        </div>}
                        <label htmlFor="youtube-auth" className="block text-sm text-zinc-300">YouTube Authentication</label>
                        <select
                            id="youtube-auth"
                            value={youtubeAuth}
                            onChange={(e) => setYoutubeAuth(e.target.value)}
                            className="input-field"
                            aria-describedby="youtube-auth-help"
                        >
                            <option value="off">Off</option>
                            <option value="brave" disabled={!braveAvailable}>Brave (Local)</option>
                        </select>
                        <p id="youtube-auth-help" className="text-xs text-zinc-400 text-left">
                            Off never reads browser cookies. Brave is opt-in for this request only; cookie values stay in local yt-dlp and are never sent to the dashboard or Gemini.
                            {!braveAvailable && ' To enable: restart the native macOS backend with OPENSHORTS_LOCAL_YOUTUBE_AUTH=1, bind backend and dashboard to 127.0.0.1, use localhost and reload. Hosted/tunneled use is not supported.'}
                        </p>
                        {youtubeAuth === 'brave' && (
                            <div className="space-y-2 text-left">
                                <label htmlFor="brave-profile" className="block text-sm text-zinc-300">Brave profile directory</label>
                                <input
                                    id="brave-profile"
                                    value={braveProfile}
                                    onChange={(e) => setBraveProfile(e.target.value)}
                                    placeholder="Default or Profile 1 — choose explicitly"
                                    pattern="Default|Profile [0-9]+"
                                    className="input-field"
                                    required
                                    aria-describedby="brave-profile-help"
                                />
                                <p id="brave-profile-help" className="text-xs text-zinc-400">
                                    In your signed-in Brave window, open brave://version and use the last folder in Profile Path (not the display name). Confirm the video plays there first. Selecting Brave authorizes local use of that profile; your account must have access and complete YouTube’s own age verification. macOS may ask for Keychain permission. No access restrictions are bypassed.
                                </p>
                            </div>
                        )}
                    </div>
                ) : (
                    <div
                        className={`border-2 border-dashed rounded-xl p-8 text-center transition-all ${file ? 'border-primary/50 bg-primary/5' : 'border-zinc-700 hover:border-zinc-500 bg-white/5'
                            }`}
                        onDragOver={(e) => e.preventDefault()}
                        onDrop={handleDrop}
                    >
                        {file ? (
                            <div className="flex items-center justify-center gap-3 text-white">
                                <FileVideo className="text-primary" />
                                <span className="font-medium">{file.name}</span>
                                <button
                                    type="button"
                                    onClick={() => setFile(null)}
                                    className="p-1 hover:bg-white/10 rounded-full"
                                >
                                    <X size={16} />
                                </button>
                            </div>
                        ) : (
                            <label className="cursor-pointer block">
                                <input
                                    type="file"
                                    accept="video/*"
                                    onChange={(e) => setFile(e.target.files?.[0] || null)}
                                    className="hidden"
                                />
                                <Upload className="mx-auto mb-3 text-zinc-500" size={24} />
                                <p className="text-zinc-400">Click to upload or drag and drop</p>
                                <p className="text-xs text-zinc-600 mt-1">MP4, MOV up to 500MB</p>
                            </label>
                        )}
                    </div>
                )}

                <div className="mt-4 pt-3 border-t border-white/5">
                    <label className="block text-xs font-medium text-zinc-400 mb-1.5 flex items-center justify-between">
                        <span>Generation Quality</span>
                        <span className="text-[10px] text-zinc-500">Native source crop · original FPS</span>
                    </label>
                    <select
                        value={qualityMode}
                        onChange={(e) => setQualityMode(e.target.value)}
                        className="w-full bg-zinc-900 border border-white/10 rounded-xl px-3 py-2 text-xs text-white focus:outline-none focus:border-primary transition-all cursor-pointer"
                    >
                        <option value="none">Keep Original Quality (no upscale or sharpening)</option>
                    </select>
                    <p className="mt-2 text-xs text-zinc-400">Download the highest usable original streams, including 1440p/4K when available. Source crop limits real detail; output stays native. Finish edits and subtitles before considering optional enhancement. HDR mastering is not supported by this SDR editor.</p>
                </div>

                {!segmented && <div className="mt-3 text-xs text-zinc-300 space-y-2">
                    {intelligentEditing && <p className="text-sm text-text-muted">Intelligent editing is on. Captions and opening treatments are applied when supported by the clip.</p>}
                    <label className="flex items-center gap-2"><input type="checkbox" checked={polish} onChange={e => setTrimOverride(e.target.checked)} /> Trim silence and isolated fillers after the opening</label>
                    {polish && <label className="flex items-center gap-2">Minimum silence (seconds)
                        <input className="w-20 rounded bg-zinc-900 px-2 py-1" type="number" min="0.4" max="5" step="0.1" required value={silence} onChange={e => setSilence(e.target.value)} />
                    </label>}
                </div>}
                <BrandingPreferences csrfToken={csrfToken} />
                {mode === 'url' && !segmented && <SourcePublishingConsent key={url} onChange={setAutoAuthorization} />}

                <label className="flex items-start gap-2 mt-4 text-xs text-zinc-400 cursor-pointer select-none">
                    <input
                        type="checkbox"
                        checked={acknowledged}
                        onChange={(e) => setAcknowledged(e.target.checked)}
                        className="mt-0.5 accent-primary cursor-pointer"
                    />
                    <span>
                        {segmented ? 'I confirm YouTube permits this download and I have the rights to reuse the source in Shorts. This does not approve any upload. ' : 'I confirm I own this content or have the rights to process it. For a YouTube URL, only use a download the platform expressly allows or one covered by its permission; otherwise use an authorized local master. '}See our <a href="/#legal" target="_blank" rel="noopener noreferrer" className="text-primary underline" onClick={(e) => e.stopPropagation()}>local use and privacy notice</a>.
                    </span>
                </label>

                {segmentError&&<p role="alert" className="mt-3 text-amber-200">{segmentError}</p>}
                <button
                    type="submit"
                    disabled={isProcessing || segmentBusy || !acknowledged || (mode === 'url' && !url) || (mode === 'file' && !file) || (segmented && youtubeAuth!=='off')}
                    className="w-full btn-primary mt-4 flex items-center justify-center gap-2"
                >
                    {isProcessing ? (
                        <>
                            <div className="w-5 h-5 border-2 border-white/30 border-t-white rounded-full animate-spin" />
                            Processing Video...
                        </>
                    ) : (
                        <>
                            {segmented ? (segmentBusy ? 'Saving segmented job…' : 'Start segmented processing') : mode === 'url' && autoAuthorization ? 'Generate & Queue for YouTube Review' : 'Generate Clips'}
                        </>
                    )}
                </button>
            </form>
            {segmentedEnabled&&<div className="mt-4"><SegmentedJobs refresh={segmentRefresh} onOpen={onOpen}/></div>}
        </div>
    );
}
