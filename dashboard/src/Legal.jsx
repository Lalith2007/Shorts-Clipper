import React from 'react';
import { ArrowLeft } from 'lucide-react';

const ISSUES_URL = 'https://github.com/Lalith2007/Shorts-Clipper/issues';

function Section({ title, children }) {
    return (
        <section className="mb-7">
            <h2 className="text-lg font-bold text-white mb-2">{title}</h2>
            <div className="text-zinc-300 leading-relaxed space-y-2 text-sm">{children}</div>
        </section>
    );
}

export default function Legal() {
    return (
        <div className="min-h-screen bg-bg text-white">
            <header className="border-b border-white/5 sticky top-0 bg-bg/95 backdrop-blur z-10">
                <div className="max-w-3xl mx-auto px-6 py-4">
                    <button type="button" onClick={() => { window.location.hash = ''; }}
                        className="text-zinc-400 hover:text-white flex items-center gap-2">
                        <ArrowLeft size={16} aria-hidden="true" /> Back
                    </button>
                </div>
            </header>
            <main className="max-w-3xl mx-auto px-6 py-12">
                <h1 className="text-3xl md:text-4xl font-bold mb-8">Local use and privacy</h1>
                <Section title="Use authorized media">
                    <p>Only process videos you own or have permission to use. For URLs, use only downloads the platform permits. Confirm that you also have publishing rights before uploading any finished clip.</p>
                </Section>
                <Section title="Data on this computer">
                    <p>Shorts-Clipper is self-hosted. Working media, finished videos, transcripts, preferences, and publishing records can persist locally. Finished packs are not removed by the working files’ retention timer. Treat the installation and its backups as private.</p>
                    <p>Keys entered into the dashboard can be saved in browser storage. Some values are reversibly obfuscated, not encrypted at rest. Prefer the backend configuration for Gemini. Native YouTube OAuth tokens use your OS keyring.</p>
                </Section>
                <Section title="External services">
                    <p>AI analysis can send transcript and video evidence to Gemini or an explicitly configured fallback. Optional services for dubbing, generated media, storage, social posting, and YouTube can receive the data needed by those features. Check each provider’s terms and charges before enabling it. Generating a clip does not authorize upload.</p>
                </Section>
                <Section title="About this project">
                    <p>This independent project builds on <a className="text-primary underline" href="https://github.com/mutonby/openshorts" target="_blank" rel="noopener noreferrer">OpenShorts by mutonby</a>. Keep this app on loopback. For a software issue, use <a className="text-primary underline" href={ISSUES_URL} target="_blank" rel="noopener noreferrer">the Shorts-Clipper issue tracker</a>. Don’t include credentials, private media, or channel records.</p>
                </Section>
            </main>
        </div>
    );
}
