export { cn } from "cn"

// `path` if it stays on `origin`, otherwise "/", so a crafted ?redirect= can't send someone
// to another site after they sign in. URL parsing drops tabs and newlines as a browser does.
export function sameOriginPath(path: string | undefined, origin: string) {
  try {
    const url = new URL(path || "/", origin)
    return url.origin === origin ? url.pathname + url.search + url.hash : "/"
  } catch {
    return "/"
  }
}
