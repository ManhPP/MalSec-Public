export function submissionFileUrl(path, download = false) {
  return `/api/submissions/file?path=${encodeURIComponent(path)}${download ? '&download=true' : ''}`
}

export async function fetchFile(url, signal) {
  const response = await fetch(url, {
    headers: { 'Authorization': `Bearer ${localStorage.getItem('malsec_token')}` },
    signal
  })
  if (!response.ok) {
    const error = await response.json().catch(() => ({}))
    throw new Error(error.detail || `Unable to access file (HTTP ${response.status})`)
  }
  return response
}

export async function downloadFile(url, filename) {
  const response = await fetchFile(url)
  const blob = await response.blob()
  const objectUrl = URL.createObjectURL(blob)
  const link = document.createElement('a')
  const disposition = response.headers.get('Content-Disposition') || ''
  const serverName = disposition.match(/filename="?([^";]+)"?/i)?.[1]
  link.href = objectUrl
  link.download = filename || serverName || 'download'
  document.body.appendChild(link)
  link.click()
  link.remove()
  // Allow the browser to start consuming the Blob before releasing it.
  setTimeout(() => URL.revokeObjectURL(objectUrl), 60000)
}
