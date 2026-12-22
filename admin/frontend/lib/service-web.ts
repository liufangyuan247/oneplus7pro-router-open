export function serviceWebURL(
  service: { Name: string; webUrl: string; secureWebUrl?: string; webScheme?: string },
  hostname: string,
): string {
  const entry = service.secureWebUrl || service.webUrl;
  if (!entry || !entry.startsWith(":")) {
    throw new Error("Invalid service entry");
  }
  const host = hostname.includes(":") && !hostname.startsWith("[")
    ? `[${hostname}]` : hostname;
  const scheme = service.secureWebUrl || service.webScheme === "https" ? "https" : "http";
  const target = new URL(`${scheme}://${host}${entry}`);
  if (target.pathname === "/" && !target.hash) {
    if (service.Name === "cpa") target.pathname = "/management.html";
    if (service.Name === "rclone") target.hash = "/dashboard";
  }
  return target.href;
}
