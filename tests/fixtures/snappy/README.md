# Snappy fixtures

`firefox-cache-body.final` is a Cache API body file written by Firefox 161.0 on Linux, a
Snappy framed stream whose chunk CRC leaves out CRC-32C's final inversion. SHA-256
`9331452635d142a4bf6b27b9b3901f6dd662629e9b75054eb34906298d242617`. It decodes to
`hello snappy ` 1000 times. To make one, run this in the console of an `https` page,
then copy the new file from the profile's `storage/default/<origin>/cache/morgue/`:

```js
(await caches.open('snappy-test')).put('/snappy-test', new Response('hello snappy '.repeat(1000)))
```

Used by `packages/archivey-compressors/tests/test_snappy_framed.py`.
