import React, { useEffect, useState } from 'react'
import { fetchFile } from '../lib/files'

export default function SubmissionImage({ src, alt, ...props }) {
  const [image, setImage] = useState(null)
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    let objectUrl
    setError('')
    setImage(null)
    fetchFile(src, controller.signal)
      .then(response => response.blob())
      .then(blob => {
        if (controller.signal.aborted) return
        objectUrl = URL.createObjectURL(blob)
        setImage({ src, url: objectUrl })
      })
      .catch(err => { if (!controller.signal.aborted) setError(err.message) })
    return () => {
      controller.abort()
      if (objectUrl) URL.revokeObjectURL(objectUrl)
    }
  }, [src])
  if (error) return <span role="alert">{error}</span>
  if (!image || image.src !== src) return <span>Loading image…</span>
  return <img {...props} src={image.url} alt={alt} />
}
