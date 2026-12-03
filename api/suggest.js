const REPO = "mtouloup/cy-spending-watch";

export default async function handler(req, res) {
  res.setHeader("Access-Control-Allow-Origin", "*");
  res.setHeader("Access-Control-Allow-Headers", "Content-Type");

  if (req.method === "OPTIONS") return res.status(200).end();
  if (req.method !== "POST") return res.status(405).json({ error: "method not allowed" });

  const token = process.env.GITHUB_TOKEN;
  if (!token) return res.status(500).json({ error: "not configured" });

  const { title = "", body = "" } = req.body || {};
  const t = String(title).trim().slice(0, 200) || "Αίτημα χωρίς τίτλο";
  const b = String(body).trim().slice(0, 5000) || "(χωρίς περιγραφή)";

  const r = await fetch(`https://api.github.com/repos/${REPO}/issues`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/vnd.github+json",
      "Content-Type": "application/json",
      "X-GitHub-Api-Version": "2022-11-28",
    },
    body: JSON.stringify({
      title: t,
      body: b + "\n\n---\n*Υποβλήθηκε μέσω cy-spending-watch*",
      labels: ["feature-request"],
    }),
  });

  if (!r.ok) return res.status(500).json({ error: `GitHub error ${r.status}` });
  const data = await r.json();
  return res.status(200).json({ url: data.html_url });
}
