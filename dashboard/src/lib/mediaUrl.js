// A saved media path is often relative when Vite proxies the backend.
export function absoluteMediaUrl(value, base = globalThis.location?.href) {
    return new URL(value, base).href;
}

export function brandingLogoUrl(videoUrl, page = globalThis.location?.href) {
    const source = new URL(videoUrl, page);
    return new URL('/api/branding/logo', source.protocol === 'blob:' ? page : source.href).href;
}
