await (async () => {
  // Run on https://www.fab.com/listings/<id>. Returns one line of JSON for `fab.py learn`.
  const id = location.pathname.split("/").pop();
  const data = document.getElementById("js-json-data-prefetched-data");
  const listing = data && JSON.parse(data.textContent)["/i/listings/" + id];
  if (!listing) return "No listing data on this page: " + document.title;
  // Engine versions arrive after the page does, in a row: a label with "Unreal Engine", then "4.27 – 5.8".
  const unreal = listing.assetFormats.some((f) => f.assetFormatType.code === "unreal-engine");
  let versions = [];
  for (let i = 0; unreal && !versions.length && i < 20; i++) {
    if (i) await new Promise((r) => setTimeout(r, 300));
    const row = [...document.querySelectorAll("main div")].find((e) => e.children.length === 2 &&
      /Unreal\sEngine/.test(e.children[0].textContent) && /^\d\.\d/.test(e.children[1].textContent.trim()));
    versions = row ? row.children[1].textContent.match(/\d\.\d+/g) : [];
  }
  const text = new DOMParser().parseFromString(
    listing.description.replace(/<(br|\/p|\/li|\/h\d)[^>]*>/g, " $&"), "text/html").body.textContent;
  // 640 px copies; for 18+ content the 144 px one, which Fab keeps blurred.
  const width = listing.isMature ? 144 : 640;
  const images = [...listing.thumbnails, ...listing.medias.filter((m) => m.type === "image")]
    .map((m) => m.images.find((i) => i.width === width)?.url).filter(Boolean).slice(0, 4);
  return JSON.stringify({
    listingId: id, title: listing.title, seller: listing.user.sellerName, listingType: listing.listingType,
    category: listing.category?.path, tags: listing.tags.map((t) => t.name),
    description: text.replace(/\s+/g, " ").trim().slice(0, 1500),
    rating: listing.ratings?.averageRating, ratingCount: listing.ratings?.total,
    assetFormats: listing.assetFormats.map((f) => f.assetFormatType.code),
    engineVersions: [...new Set(versions)].map((v) => "UE_" + v),
    licenseSlugs: listing.licenses.map((l) => l.slug),
    publishedAt: listing.publishedAt, fabUrl: location.origin + location.pathname,
    images, isMature: listing.isMature,
  });
})()
