use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::path::Path;

const SIG_EOCD: u32 = 0x0605_4b50;
const SIG_CD: u32 = 0x0201_4b50;
const SIG_LFH: u32 = 0x0403_4b50;

const EOCD_LEN: usize = 22;
const CD_HEADER_LEN: usize = 46;
const LFH_HEADER_LEN: usize = 30;
const MAX_EOCD_SCAN: usize = 65_557;
const MAX_CD_BYTES: usize = 64 * 1024 * 1024;
const MAX_ENTRY_BYTES: usize = 64 * 1024 * 1024;

const MAX_HUFF_BITS: usize = 15;

const CL_ORDER: [usize; 19] = [
    16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15,
];

const LEN_BASE: [u16; 29] = [
    3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15, 17, 19, 23, 27, 31, 35, 43, 51, 59, 67, 83, 99, 115, 131,
    163, 195, 227, 258,
];
const LEN_EXTRA: [u8; 29] = [
    0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 0,
];

const DIST_BASE: [u16; 30] = [
    1, 2, 3, 4, 5, 7, 9, 13, 17, 25, 33, 49, 65, 97, 129, 193, 257, 385, 513, 769, 1025, 1537,
    2049, 3073, 4097, 6145, 8193, 12289, 16385, 24577,
];
const DIST_EXTRA: [u8; 30] = [
    0, 0, 0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6, 7, 7, 8, 8, 9, 9, 10, 10, 11, 11, 12, 12, 13,
    13,
];

const CRC32_TABLE: [u32; 256] = make_crc32_table();

const fn make_crc32_table() -> [u32; 256] {
    let mut table = [0u32; 256];
    let mut i = 0;
    while i < 256 {
        let mut c = i as u32;
        let mut k = 0;
        while k < 8 {
            if c & 1 != 0 {
                c = 0xEDB8_8320 ^ (c >> 1);
            } else {
                c >>= 1;
            }
            k += 1;
        }
        table[i] = c;
        i += 1;
    }
    table
}

fn crc32(bytes: &[u8]) -> u32 {
    let mut crc = 0xFFFF_FFFFu32;
    for &b in bytes {
        crc = CRC32_TABLE[((crc ^ b as u32) & 0xFF) as usize] ^ (crc >> 8);
    }
    !crc
}

fn le_u16(b: &[u8], off: usize) -> u16 {
    u16::from_le_bytes([b[off], b[off + 1]])
}

fn le_u32(b: &[u8], off: usize) -> u32 {
    u32::from_le_bytes([b[off], b[off + 1], b[off + 2], b[off + 3]])
}

struct CdEntry {
    name: String,
    flags: u16,
    method: u16,
    crc32: u32,
    comp_size: u32,
    uncomp_size: u32,
    local_header_offset: u32,
}

struct CentralDir {
    base_offset: u64,
    entries: Vec<CdEntry>,
}

/// Read a single entry from a ZIP archive (including self-extracting or signed
/// binaries such as `ResolveMCP` with a prepended executable prefix and/or
/// trailing code signature after EOCD).
///
/// Returns `Ok(Some(bytes))` if found, `Ok(None)` if the archive is valid and
/// does not contain `entry_name`, or `Err(...)` if the file cannot be read or
/// the archive/entry is malformed or unsupported.
pub fn read_entry(zip_path: &Path, entry_name: &str) -> Result<Option<Vec<u8>>, String> {
    let mut file =
        File::open(zip_path).map_err(|e| format!("Failed to open {}: {e}", zip_path.display()))?;
    let file_len = file
        .metadata()
        .map_err(|e| format!("Failed to stat {}: {e}", zip_path.display()))?
        .len();
    read_entry_from_reader(&mut file, file_len, entry_name)
        .map_err(|e| format!("{}: {e}", zip_path.display()))
}

fn read_entry_from_reader<R: Read + Seek>(
    reader: &mut R,
    file_len: u64,
    entry_name: &str,
) -> Result<Option<Vec<u8>>, String> {
    let cd = locate_central_directory(reader, file_len)?;
    let Some(entry) = cd.entries.iter().find(|e| e.name == entry_name) else {
        return Ok(None);
    };

    if entry.flags & 0x0001 != 0 {
        return Err(format!("Encrypted ZIP entry not supported: {entry_name}"));
    }

    let lfh_pos = cd
        .base_offset
        .checked_add(entry.local_header_offset as u64)
        .ok_or_else(|| "ZIP local file header offset overflow".to_string())?;
    if lfh_pos
        .checked_add(LFH_HEADER_LEN as u64)
        .map_or(true, |end| end > file_len)
    {
        return Err("Truncated ZIP local file header".into());
    }

    let mut lfh = [0u8; LFH_HEADER_LEN];
    read_at(reader, lfh_pos, &mut lfh)?;
    if le_u32(&lfh, 0) != SIG_LFH {
        return Err("Invalid ZIP local file header signature".into());
    }

    let lfh_name_len = le_u16(&lfh, 26) as u64;
    let lfh_extra_len = le_u16(&lfh, 28) as u64;
    let data_pos = lfh_pos
        .checked_add(LFH_HEADER_LEN as u64)
        .and_then(|p| p.checked_add(lfh_name_len))
        .and_then(|p| p.checked_add(lfh_extra_len))
        .ok_or_else(|| "ZIP entry data offset overflow".to_string())?;

    let comp_size = entry.comp_size as usize;
    let uncomp_size = entry.uncomp_size as usize;
    if uncomp_size > MAX_ENTRY_BYTES || comp_size > MAX_ENTRY_BYTES {
        return Err(format!("ZIP entry exceeds size limit: {entry_name}"));
    }
    if data_pos
        .checked_add(entry.comp_size as u64)
        .map_or(true, |end| end > file_len)
    {
        return Err(format!("Truncated ZIP entry data: {entry_name}"));
    }

    let mut compressed = vec![0u8; comp_size];
    read_at(reader, data_pos, &mut compressed)?;

    let out = match entry.method {
        0 => {
            if comp_size != uncomp_size {
                return Err(format!(
                    "Stored ZIP entry size mismatch: compressed {comp_size} != uncompressed {uncomp_size}"
                ));
            }
            compressed
        }
        8 => {
            let inflated = inflate_raw(&compressed, uncomp_size)?;
            if inflated.len() != uncomp_size {
                return Err(format!(
                    "Deflated ZIP entry size mismatch: got {} bytes, expected {uncomp_size}",
                    inflated.len()
                ));
            }
            inflated
        }
        other => {
            return Err(format!("Unsupported ZIP compression method: {other}"));
        }
    };

    let actual_crc = crc32(&out);
    if actual_crc != entry.crc32 {
        return Err(format!(
            "ZIP CRC-32 mismatch for {entry_name}: got {actual_crc:#010x}, expected {:#010x}",
            entry.crc32
        ));
    }

    Ok(Some(out))
}

fn read_at<R: Read + Seek>(reader: &mut R, offset: u64, buf: &mut [u8]) -> Result<(), String> {
    reader
        .seek(SeekFrom::Start(offset))
        .map_err(|e| format!("Seek failed: {e}"))?;
    reader
        .read_exact(buf)
        .map_err(|e| format!("Read failed: {e}"))
}

fn locate_central_directory<R: Read + Seek>(
    reader: &mut R,
    file_len: u64,
) -> Result<CentralDir, String> {
    if file_len < EOCD_LEN as u64 {
        return Err("Invalid ZIP archive: file too short".into());
    }

    let tail_len = file_len.min(MAX_EOCD_SCAN as u64) as usize;
    let tail_start = file_len - tail_len as u64;
    let mut tail = vec![0u8; tail_len];
    read_at(reader, tail_start, &mut tail)?;

    for i in (0..=tail_len - EOCD_LEN).rev() {
        if le_u32(&tail, i) != SIG_EOCD {
            continue;
        }
        let disk_num = le_u16(&tail, i + 4);
        let cd_disk = le_u16(&tail, i + 6);
        let entries_disk = le_u16(&tail, i + 8);
        let entries_total = le_u16(&tail, i + 10);
        let cd_size = le_u32(&tail, i + 12) as u64;
        let cd_offset = le_u32(&tail, i + 16) as u64;
        let comment_len = le_u16(&tail, i + 20) as u64;

        if disk_num != 0 || cd_disk != 0 || entries_disk != entries_total {
            continue;
        }
        if entries_total == u16::MAX || cd_size == u32::MAX as u64 || cd_offset == u32::MAX as u64 {
            continue;
        }

        let eocd_pos = tail_start + i as u64;
        let Some(eocd_end) = eocd_pos
            .checked_add(EOCD_LEN as u64)
            .and_then(|p| p.checked_add(comment_len))
        else {
            continue;
        };
        if eocd_end > file_len {
            continue;
        }

        let Some(cd_pos) = eocd_pos.checked_sub(cd_size) else {
            continue;
        };
        let Some(base_offset) = cd_pos.checked_sub(cd_offset) else {
            continue;
        };

        if entries_total == 0 {
            if cd_size == 0 && eocd_end == file_len {
                return Ok(CentralDir {
                    base_offset,
                    entries: Vec::new(),
                });
            }
            continue;
        }

        if cd_size < CD_HEADER_LEN as u64 || cd_size > MAX_CD_BYTES as u64 {
            continue;
        }

        let mut cd_bytes = vec![0u8; cd_size as usize];
        if read_at(reader, cd_pos, &mut cd_bytes).is_err() {
            continue;
        }
        if let Ok(entries) = parse_central_directory(&cd_bytes, entries_total as usize) {
            return Ok(CentralDir {
                base_offset,
                entries,
            });
        }
    }

    Err("Invalid ZIP archive: End of Central Directory not found".into())
}

fn parse_central_directory(cd: &[u8], expected_entries: usize) -> Result<Vec<CdEntry>, String> {
    let mut entries = Vec::with_capacity(expected_entries);
    let mut pos = 0usize;

    for _ in 0..expected_entries {
        if pos + CD_HEADER_LEN > cd.len() {
            return Err("Truncated ZIP central directory header".into());
        }
        if le_u32(cd, pos) != SIG_CD {
            return Err("Invalid ZIP central directory signature".into());
        }

        let flags = le_u16(cd, pos + 8);
        let method = le_u16(cd, pos + 10);
        let crc = le_u32(cd, pos + 16);
        let comp_size = le_u32(cd, pos + 20);
        let uncomp_size = le_u32(cd, pos + 24);
        let name_len = le_u16(cd, pos + 28) as usize;
        let extra_len = le_u16(cd, pos + 30) as usize;
        let comment_len = le_u16(cd, pos + 32) as usize;
        let local_header_offset = le_u32(cd, pos + 42);

        let name_start = pos + CD_HEADER_LEN;
        let Some(name_end) = name_start.checked_add(name_len) else {
            return Err("ZIP entry name length overflow".into());
        };
        let Some(next_pos) = name_end
            .checked_add(extra_len)
            .and_then(|p| p.checked_add(comment_len))
        else {
            return Err("ZIP central directory entry overflow".into());
        };
        if next_pos > cd.len() {
            return Err("Truncated ZIP central directory entry".into());
        }

        let name = String::from_utf8_lossy(&cd[name_start..name_end]).into_owned();
        entries.push(CdEntry {
            name,
            flags,
            method,
            crc32: crc,
            comp_size,
            uncomp_size,
            local_header_offset,
        });
        pos = next_pos;
    }

    if pos != cd.len() {
        return Err("Trailing bytes in ZIP central directory".into());
    }
    Ok(entries)
}

struct BitReader<'a> {
    data: &'a [u8],
    byte_pos: usize,
    bit_buf: u64,
    bit_len: u32,
}

impl<'a> BitReader<'a> {
    fn new(data: &'a [u8]) -> Self {
        Self {
            data,
            byte_pos: 0,
            bit_buf: 0,
            bit_len: 0,
        }
    }

    fn read_bits(&mut self, n: u32) -> Result<u32, String> {
        if n == 0 {
            return Ok(0);
        }
        while self.bit_len < n {
            if self.byte_pos >= self.data.len() {
                return Err("Truncated DEFLATE stream".into());
            }
            self.bit_buf |= (self.data[self.byte_pos] as u64) << self.bit_len;
            self.byte_pos += 1;
            self.bit_len += 8;
        }
        let mask = (1u64 << n) - 1;
        let val = (self.bit_buf & mask) as u32;
        self.bit_buf >>= n;
        self.bit_len -= n;
        Ok(val)
    }

    fn align_to_byte(&mut self) {
        let drop = self.bit_len & 7;
        self.bit_buf >>= drop;
        self.bit_len -= drop;
        let whole_bytes = (self.bit_len / 8) as usize;
        self.byte_pos -= whole_bytes;
        self.bit_buf = 0;
        self.bit_len = 0;
    }

    fn read_aligned_u16(&mut self) -> Result<u16, String> {
        let bytes = self.read_aligned_slice(2)?;
        Ok(u16::from_le_bytes([bytes[0], bytes[1]]))
    }

    fn read_aligned_slice(&mut self, n: usize) -> Result<&'a [u8], String> {
        let Some(end) = self.byte_pos.checked_add(n) else {
            return Err("DEFLATE stored block length overflow".into());
        };
        if end > self.data.len() {
            return Err("Truncated DEFLATE stored block".into());
        }
        let slice = &self.data[self.byte_pos..end];
        self.byte_pos = end;
        Ok(slice)
    }
}

struct HuffmanTable {
    counts: [u16; MAX_HUFF_BITS + 1],
    symbols: Vec<u16>,
}

impl HuffmanTable {
    fn build(lengths: &[u8]) -> Result<Self, String> {
        let mut counts = [0u16; MAX_HUFF_BITS + 1];
        for &len in lengths {
            let l = len as usize;
            if l > MAX_HUFF_BITS {
                return Err(format!("Invalid Huffman code length: {l}"));
            }
            if l > 0 {
                counts[l] = counts[l]
                    .checked_add(1)
                    .ok_or_else(|| "Huffman symbol count overflow".to_string())?;
            }
        }

        let mut left: i32 = 1;
        for &count in &counts[1..=MAX_HUFF_BITS] {
            left <<= 1;
            left -= count as i32;
            if left < 0 {
                return Err("Oversubscribed Huffman tree".into());
            }
        }

        let mut offsets = [0usize; MAX_HUFF_BITS + 1];
        let mut total = 0usize;
        for len in 1..=MAX_HUFF_BITS {
            offsets[len] = total;
            total += counts[len] as usize;
        }

        let mut symbols = vec![0u16; total];
        for (sym, &len) in lengths.iter().enumerate() {
            let l = len as usize;
            if l > 0 {
                symbols[offsets[l]] = sym as u16;
                offsets[l] += 1;
            }
        }

        Ok(Self { counts, symbols })
    }

    fn decode(&self, reader: &mut BitReader<'_>) -> Result<u16, String> {
        let mut code: i32 = 0;
        let mut first: i32 = 0;
        let mut index: i32 = 0;

        for len in 1..=MAX_HUFF_BITS {
            code |= reader.read_bits(1)? as i32;
            let count = self.counts[len] as i32;
            if code - count < first {
                let sym_idx = (index + (code - first)) as usize;
                return Ok(self.symbols[sym_idx]);
            }
            index += count;
            first = (first + count) << 1;
            code <<= 1;
        }

        Err("Invalid Huffman code in DEFLATE stream".into())
    }
}

fn fixed_huffman_tables() -> Result<(HuffmanTable, HuffmanTable), String> {
    let mut lit_lengths = [0u8; 288];
    lit_lengths[..144].fill(8);
    lit_lengths[144..256].fill(9);
    lit_lengths[256..280].fill(7);
    lit_lengths[280..288].fill(8);
    let dist_lengths = [5u8; 32];
    Ok((
        HuffmanTable::build(&lit_lengths)?,
        HuffmanTable::build(&dist_lengths)?,
    ))
}

fn dynamic_huffman_tables(
    reader: &mut BitReader<'_>,
) -> Result<(HuffmanTable, HuffmanTable), String> {
    let hlit = reader.read_bits(5)? as usize + 257;
    let hdist = reader.read_bits(5)? as usize + 1;
    let hclen = reader.read_bits(4)? as usize + 4;
    if hlit > 286 {
        return Err(format!("Invalid DEFLATE HLIT count: {hlit}"));
    }

    let mut cl_lengths = [0u8; 19];
    for &slot in &CL_ORDER[..hclen] {
        cl_lengths[slot] = reader.read_bits(3)? as u8;
    }
    let cl_table = HuffmanTable::build(&cl_lengths)?;

    let total = hlit + hdist;
    let mut lengths = Vec::with_capacity(total);
    while lengths.len() < total {
        let sym = cl_table.decode(reader)?;
        match sym {
            0..=15 => lengths.push(sym as u8),
            16 => {
                let Some(&prev) = lengths.last() else {
                    return Err("DEFLATE repeat code 16 with no previous length".into());
                };
                let repeat = reader.read_bits(2)? as usize + 3;
                if lengths.len() + repeat > total {
                    return Err("DEFLATE code length repeat overflow".into());
                }
                lengths.resize(lengths.len() + repeat, prev);
            }
            17 => {
                let repeat = reader.read_bits(3)? as usize + 3;
                if lengths.len() + repeat > total {
                    return Err("DEFLATE code length zero-repeat overflow".into());
                }
                lengths.resize(lengths.len() + repeat, 0);
            }
            18 => {
                let repeat = reader.read_bits(7)? as usize + 11;
                if lengths.len() + repeat > total {
                    return Err("DEFLATE code length zero-repeat overflow".into());
                }
                lengths.resize(lengths.len() + repeat, 0);
            }
            _ => return Err(format!("Invalid DEFLATE code-length symbol: {sym}")),
        }
    }

    if lengths[256] == 0 {
        return Err("DEFLATE dynamic block missing end-of-block symbol".into());
    }

    let lit_table = HuffmanTable::build(&lengths[..hlit])?;
    let dist_table = HuffmanTable::build(&lengths[hlit..])?;
    Ok((lit_table, dist_table))
}

fn decode_huffman_block(
    reader: &mut BitReader<'_>,
    lit_table: &HuffmanTable,
    dist_table: &HuffmanTable,
    out: &mut Vec<u8>,
    max_out_size: usize,
) -> Result<(), String> {
    loop {
        let sym = lit_table.decode(reader)?;
        match sym {
            0..=255 => {
                if out.len() >= max_out_size {
                    return Err("DEFLATE output exceeds expected size".into());
                }
                out.push(sym as u8);
            }
            256 => return Ok(()),
            257..=285 => {
                let li = (sym - 257) as usize;
                let extra_len = reader.read_bits(LEN_EXTRA[li] as u32)? as usize;
                let length = LEN_BASE[li] as usize + extra_len;

                let dsym = dist_table.decode(reader)? as usize;
                if dsym >= DIST_BASE.len() {
                    return Err(format!("Invalid DEFLATE distance symbol: {dsym}"));
                }
                let extra_dist = reader.read_bits(DIST_EXTRA[dsym] as u32)? as usize;
                let dist = DIST_BASE[dsym] as usize + extra_dist;

                if dist == 0 || dist > out.len() {
                    return Err(format!(
                        "DEFLATE back-reference out of bounds: dist={dist}, out_len={}",
                        out.len()
                    ));
                }
                if out.len().saturating_add(length) > max_out_size {
                    return Err("DEFLATE output exceeds expected size".into());
                }

                for _ in 0..length {
                    let b = out[out.len() - dist];
                    out.push(b);
                }
            }
            _ => return Err(format!("Invalid DEFLATE literal/length symbol: {sym}")),
        }
    }
}

fn inflate_raw(input: &[u8], expected_size: usize) -> Result<Vec<u8>, String> {
    let mut reader = BitReader::new(input);
    let max_out_size = expected_size.min(MAX_ENTRY_BYTES);
    let mut out = Vec::with_capacity(max_out_size.min(1024 * 1024));

    loop {
        let bfinal = reader.read_bits(1)?;
        let btype = reader.read_bits(2)?;

        match btype {
            0 => {
                reader.align_to_byte();
                let len = reader.read_aligned_u16()?;
                let nlen = reader.read_aligned_u16()?;
                if len != !nlen {
                    return Err("Invalid DEFLATE stored block length complement".into());
                }
                let len = len as usize;
                if out.len().saturating_add(len) > max_out_size {
                    return Err("DEFLATE output exceeds expected size".into());
                }
                out.extend_from_slice(reader.read_aligned_slice(len)?);
            }
            1 => {
                let (lit, dist) = fixed_huffman_tables()?;
                decode_huffman_block(&mut reader, &lit, &dist, &mut out, max_out_size)?;
            }
            2 => {
                let (lit, dist) = dynamic_huffman_tables(&mut reader)?;
                decode_huffman_block(&mut reader, &lit, &dist, &mut out, max_out_size)?;
            }
            _ => return Err(format!("Invalid DEFLATE block type: {btype}")),
        }

        if bfinal != 0 {
            break;
        }
    }

    Ok(out)
}

#[cfg(test)]
pub(crate) fn test_stored_zip(entries: &[(&str, &[u8])]) -> Vec<u8> {
    let specs: Vec<tests::ZipEntrySpec<'_>> = entries
        .iter()
        .map(|&(name, data)| tests::ZipEntrySpec {
            name,
            method: 0,
            compressed: data,
            uncompressed: data,
        })
        .collect();
    tests::build_zip(&[], &specs, &[], &[])
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::io::Cursor;
    use std::time::{SystemTime, UNIX_EPOCH};

    pub(super) struct ZipEntrySpec<'a> {
        pub(super) name: &'a str,
        pub(super) method: u16,
        pub(super) compressed: &'a [u8],
        pub(super) uncompressed: &'a [u8],
    }

    pub(super) fn build_zip(
        prefix: &[u8],
        entries: &[ZipEntrySpec<'_>],
        comment: &[u8],
        trailing: &[u8],
    ) -> Vec<u8> {
        let mut buf = Vec::new();
        buf.extend_from_slice(prefix);
        let zip_start = buf.len();
        let mut local_offsets = Vec::with_capacity(entries.len());

        for e in entries {
            local_offsets.push((buf.len() - zip_start) as u32);
            let c = crc32(e.uncompressed);
            buf.extend_from_slice(&SIG_LFH.to_le_bytes());
            buf.extend_from_slice(&20u16.to_le_bytes()); // version needed
            buf.extend_from_slice(&0u16.to_le_bytes()); // flags
            buf.extend_from_slice(&e.method.to_le_bytes());
            buf.extend_from_slice(&0u16.to_le_bytes()); // mod time
            buf.extend_from_slice(&0u16.to_le_bytes()); // mod date
            buf.extend_from_slice(&c.to_le_bytes());
            buf.extend_from_slice(&(e.compressed.len() as u32).to_le_bytes());
            buf.extend_from_slice(&(e.uncompressed.len() as u32).to_le_bytes());
            buf.extend_from_slice(&(e.name.len() as u16).to_le_bytes());
            buf.extend_from_slice(&0u16.to_le_bytes()); // extra len
            buf.extend_from_slice(e.name.as_bytes());
            buf.extend_from_slice(e.compressed);
        }

        let cd_start = buf.len() - zip_start;
        for (e, &rel_off) in entries.iter().zip(&local_offsets) {
            let c = crc32(e.uncompressed);
            buf.extend_from_slice(&SIG_CD.to_le_bytes());
            buf.extend_from_slice(&20u16.to_le_bytes()); // version made by
            buf.extend_from_slice(&20u16.to_le_bytes()); // version needed
            buf.extend_from_slice(&0u16.to_le_bytes()); // flags
            buf.extend_from_slice(&e.method.to_le_bytes());
            buf.extend_from_slice(&0u16.to_le_bytes()); // mod time
            buf.extend_from_slice(&0u16.to_le_bytes()); // mod date
            buf.extend_from_slice(&c.to_le_bytes());
            buf.extend_from_slice(&(e.compressed.len() as u32).to_le_bytes());
            buf.extend_from_slice(&(e.uncompressed.len() as u32).to_le_bytes());
            buf.extend_from_slice(&(e.name.len() as u16).to_le_bytes());
            buf.extend_from_slice(&0u16.to_le_bytes()); // extra len
            buf.extend_from_slice(&0u16.to_le_bytes()); // comment len
            buf.extend_from_slice(&0u16.to_le_bytes()); // disk start
            buf.extend_from_slice(&0u16.to_le_bytes()); // internal attrs
            buf.extend_from_slice(&0u32.to_le_bytes()); // external attrs
            buf.extend_from_slice(&rel_off.to_le_bytes());
            buf.extend_from_slice(e.name.as_bytes());
        }
        let cd_size = (buf.len() - zip_start - cd_start) as u32;

        buf.extend_from_slice(&SIG_EOCD.to_le_bytes());
        buf.extend_from_slice(&0u16.to_le_bytes()); // disk
        buf.extend_from_slice(&0u16.to_le_bytes()); // cd disk
        buf.extend_from_slice(&(entries.len() as u16).to_le_bytes());
        buf.extend_from_slice(&(entries.len() as u16).to_le_bytes());
        buf.extend_from_slice(&cd_size.to_le_bytes());
        buf.extend_from_slice(&(cd_start as u32).to_le_bytes());
        buf.extend_from_slice(&(comment.len() as u16).to_le_bytes());
        buf.extend_from_slice(comment);
        buf.extend_from_slice(trailing);
        buf
    }

    struct BitWriter {
        bytes: Vec<u8>,
        bit_buf: u64,
        bit_len: u32,
    }

    impl BitWriter {
        fn new() -> Self {
            Self {
                bytes: Vec::new(),
                bit_buf: 0,
                bit_len: 0,
            }
        }

        fn write_bits(&mut self, val: u32, n: u32) {
            self.bit_buf |= (val as u64) << self.bit_len;
            self.bit_len += n;
            while self.bit_len >= 8 {
                self.bytes.push((self.bit_buf & 0xFF) as u8);
                self.bit_buf >>= 8;
                self.bit_len -= 8;
            }
        }

        fn write_huff(&mut self, code_msb: u32, len: u32) {
            for bit_idx in (0..len).rev() {
                self.write_bits((code_msb >> bit_idx) & 1, 1);
            }
        }

        fn finish(mut self) -> Vec<u8> {
            if self.bit_len > 0 {
                self.bytes.push((self.bit_buf & 0xFF) as u8);
            }
            self.bytes
        }
    }

    fn read_mem(zip: &[u8], name: &str) -> Result<Option<Vec<u8>>, String> {
        let mut cur = Cursor::new(zip);
        read_entry_from_reader(&mut cur, zip.len() as u64, name)
    }

    #[test]
    fn reads_stored_entry_and_missing_entry() {
        let payload = b"class UIManager:\n\tdef FindWindow(self) -> None: ...\n";
        let zip = build_zip(
            &[],
            &[ZipEntrySpec {
                name: "resources/api/ui_api.pyi",
                method: 0,
                compressed: payload,
                uncompressed: payload,
            }],
            b"test comment",
            &[],
        );

        assert_eq!(
            read_mem(&zip, "resources/api/ui_api.pyi")
                .unwrap()
                .as_deref(),
            Some(payload.as_slice())
        );
        assert_eq!(read_mem(&zip, "missing.pyi").unwrap(), None);
    }

    #[test]
    fn reads_deflate_uncompressed_and_fixed_huffman_blocks_with_lz77() {
        // Block 0 (non-final, stored): "abc"
        // Block 1 (final, fixed Huffman): literal 'd', then back-ref len=6, dist=4 -> "abcdab"
        // Combined output: "abc" + "d" + "abcdab" = "abcdabcdab"
        let mut bw = BitWriter::new();
        // Block 0: bfinal=0, btype=00
        bw.write_bits(0, 1);
        bw.write_bits(0, 2);
        // Pad to byte boundary
        bw.write_bits(0, 5);
        // LEN = 3, NLEN = !3
        bw.write_bits(3, 16);
        bw.write_bits((!3u16) as u32, 16);
        for &b in b"abc" {
            bw.write_bits(b as u32, 8);
        }
        // Block 1: bfinal=1, btype=01 (fixed Huffman)
        bw.write_bits(1, 1);
        bw.write_bits(1, 2);
        // Fixed Huffman: literal 0..=143 has 8-bit code = 0b00110000 + lit
        bw.write_huff(0x30 + b'd' as u32, 8);
        // Length 6 -> symbol 260 (257 + 3); 256..=279 have 7-bit code = sym - 256
        bw.write_huff(260 - 256, 7);
        // Distance 4 -> symbol 3 (5-bit code = 3, 0 extra bits)
        bw.write_huff(3, 5);
        // End of block: symbol 256 -> 7-bit code 0
        bw.write_huff(0, 7);
        let deflated = bw.finish();

        let expected = b"abcdabcdab";
        let zip = build_zip(
            b"FAKE_MACHO_PREFIX_1234567890",
            &[ZipEntrySpec {
                name: "fixed.txt",
                method: 8,
                compressed: &deflated,
                uncompressed: expected,
            }],
            &[],
            b"\x00\x00FAKE_CODESIG_TRAILING_BYTES",
        );

        assert_eq!(
            read_mem(&zip, "fixed.txt").unwrap().as_deref(),
            Some(expected.as_slice())
        );
    }

    #[test]
    fn reads_deflate_dynamic_huffman_block_with_overlapping_rle() {
        // Dynamic Huffman block decoding "ABABABABAB" (10 bytes):
        // Lit/len alphabet (HLIT = 258 -> 257 + 1):
        //   'A' (65): len 2 -> code 00
        //   'B' (66): len 2 -> code 01
        //   EOB (256): len 2 -> code 10
        //   len=8 (sym 262): len 2 -> code 11 -> Wait: HLIT=263 (257 + 6)
        // Dist alphabet (HDIST = 2 -> 1 + 1):
        //   dist=2 (sym 1): len 1 -> code 0
        // Code-length alphabet uses symbols 0, 1, 2, 17, 18 with 3-bit lengths:
        //   Let's assign length 3 to {0, 1, 2, 17, 18} (and 16 unused) -> canonical codes:
        //   0 -> 000, 1 -> 001, 2 -> 010, 17 -> 011, 18 -> 100
        //   CL_ORDER = [16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15]
        //   To include indices up to '1' (index 17 in CL_ORDER), HCLEN = 18 (14 + 4).
        let mut bw = BitWriter::new();
        bw.write_bits(1, 1); // bfinal
        bw.write_bits(2, 2); // btype = dynamic
        bw.write_bits(6, 5); // HLIT = 257 + 6 = 263 (symbols 0..=262)
        bw.write_bits(1, 5); // HDIST = 1 + 1 = 2 (symbols 0..=1)
        bw.write_bits(14, 4); // HCLEN = 4 + 14 = 18

        for &sym in &CL_ORDER[..18] {
            let len = match sym {
                0 | 1 | 2 | 17 | 18 => 3,
                _ => 0,
            };
            bw.write_bits(len, 3);
        }

        // Canonical 3-bit CL codes: 0=000, 1=001, 2=010, 17=011, 18=100
        let emit_zeros = |bw: &mut BitWriter, mut count: usize| {
            while count >= 11 {
                let take = count.min(138);
                bw.write_huff(0b100, 3); // sym 18
                bw.write_bits((take - 11) as u32, 7);
                count -= take;
            }
            while count >= 3 {
                let take = count.min(10);
                bw.write_huff(0b011, 3); // sym 17
                bw.write_bits((take - 3) as u32, 3);
                count -= take;
            }
            for _ in 0..count {
                bw.write_huff(0b000, 3); // sym 0
            }
        };

        // Lit/len lengths (263 entries):
        // 0..65: 65 zeros
        emit_zeros(&mut bw, 65);
        // 65 ('A'): len 2
        bw.write_huff(0b010, 3);
        // 66 ('B'): len 2
        bw.write_huff(0b010, 3);
        // 67..256: 189 zeros
        emit_zeros(&mut bw, 189);
        // 256 (EOB): len 2
        bw.write_huff(0b010, 3);
        // 257..262: 5 zeros
        emit_zeros(&mut bw, 5);
        // 262 (len 8): len 2
        bw.write_huff(0b010, 3);
        // Dist lengths (2 entries): sym 0 = 0, sym 1 = 1
        bw.write_huff(0b000, 3);
        bw.write_huff(0b001, 3);

        // Emit compressed data: 'A' (00), 'B' (01), len=8 (11), dist=2 (0), EOB (10)
        bw.write_huff(0b00, 2);
        bw.write_huff(0b01, 2);
        bw.write_huff(0b11, 2);
        bw.write_huff(0b0, 1);
        bw.write_huff(0b10, 2);
        let deflated = bw.finish();

        let expected = b"ABABABABAB";
        let zip = build_zip(
            &[],
            &[ZipEntrySpec {
                name: "dynamic.txt",
                method: 8,
                compressed: &deflated,
                uncompressed: expected,
            }],
            &[],
            &[],
        );

        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let path = std::env::temp_dir().join(format!(
            "serval-zip-test-{}-{nanos}.zip",
            std::process::id()
        ));
        fs::write(&path, &zip).unwrap();
        let got = read_entry(&path, "dynamic.txt").unwrap();
        let _ = fs::remove_file(&path);
        assert_eq!(got.as_deref(), Some(expected.as_slice()));
    }

    #[test]
    fn rejects_malformed_archives_and_bad_deflate_without_panicking() {
        // Not a ZIP / too short
        assert!(read_mem(b"not a zip", "a").is_err());
        assert!(read_mem(b"", "a").is_err());

        // Invalid DEFLATE block type 3
        let bad_btype = [0b0000_0111u8];
        let zip_bad_btype = build_zip(
            &[],
            &[ZipEntrySpec {
                name: "bad",
                method: 8,
                compressed: &bad_btype,
                uncompressed: b"x",
            }],
            &[],
            &[],
        );
        assert!(read_mem(&zip_bad_btype, "bad").is_err());

        // Out-of-bounds back-reference (dist=2 when out_len=1) in fixed Huffman
        let mut bw = BitWriter::new();
        bw.write_bits(1, 1); // bfinal
        bw.write_bits(1, 2); // fixed
        bw.write_huff(0x30 + b'A' as u32, 8);
        bw.write_huff(257 - 256, 7); // len = 3
        bw.write_huff(1, 5); // dist = 2 (> out.len() == 1)
        bw.write_huff(0, 7); // EOB
        let oob_deflate = bw.finish();
        let zip_oob = build_zip(
            &[],
            &[ZipEntrySpec {
                name: "oob",
                method: 8,
                compressed: &oob_deflate,
                uncompressed: b"AAAA",
            }],
            &[],
            &[],
        );
        let err = read_mem(&zip_oob, "oob").unwrap_err();
        assert!(err.contains("out of bounds"), "{err}");

        // Oversubscribed Huffman tree
        assert!(HuffmanTable::build(&[1, 1, 1]).is_err());

        // Truncated stored block
        let truncated_stored = [0b0000_0001u8, 10, 0, !10u8, !0u8, b'a'];
        assert!(inflate_raw(&truncated_stored, 10).is_err());

        // Bad stored block NLEN complement
        let bad_nlen = [0b0000_0001u8, 1, 0, 0, 0, b'a'];
        assert!(inflate_raw(&bad_nlen, 1).is_err());

        // Corrupted CRC-32 in archive
        let mut bad_crc = build_zip(
            &[],
            &[ZipEntrySpec {
                name: "crc.txt",
                method: 0,
                compressed: b"hello",
                uncompressed: b"hello",
            }],
            &[],
            &[],
        );
        // Flip a byte in the stored payload ("hello" -> "iello") right after LFH (30 + 7)
        bad_crc[37] ^= 1;
        let err = read_mem(&bad_crc, "crc.txt").unwrap_err();
        assert!(err.contains("CRC-32 mismatch"), "{err}");

        // Dynamic block using code-length repeat code 16 (repeat previous length)
        // and an unused (all-zero) distance table.
        let mut bw = BitWriter::new();
        bw.write_bits(1, 1); // bfinal
        bw.write_bits(2, 2); // dynamic
        bw.write_bits(0, 5); // HLIT = 257 (0..=256)
        bw.write_bits(0, 5); // HDIST = 1 (unused)
        bw.write_bits(14, 4); // HCLEN = 18
        for &sym in &CL_ORDER[..18] {
            let len = match sym {
                0 | 3 | 16 | 17 | 18 => 3,
                _ => 0,
            };
            bw.write_bits(len, 3);
        }
        // Canonical 3-bit CL codes: 0=000, 3=001, 16=010, 17=011, 18=100
        let emit_zeros = |bw: &mut BitWriter, mut count: usize| {
            while count >= 11 {
                let take = count.min(138);
                bw.write_huff(0b100, 3);
                bw.write_bits((take - 11) as u32, 7);
                count -= take;
            }
            while count >= 3 {
                let take = count.min(10);
                bw.write_huff(0b011, 3);
                bw.write_bits((take - 3) as u32, 3);
                count -= take;
            }
            for _ in 0..count {
                bw.write_huff(0b000, 3);
            }
        };
        emit_zeros(&mut bw, 65);
        bw.write_huff(0b001, 3); // sym 65 ('A') -> len 3
        bw.write_huff(0b010, 3); // repeat-16
        bw.write_bits(0, 2); // repeat 3 times -> 66 ('B'), 67 ('C'), 68 ('D') -> len 3
        emit_zeros(&mut bw, 256 - 69);
        bw.write_huff(0b001, 3); // sym 256 (EOB) -> len 3
        bw.write_huff(0b000, 3); // dist sym 0 -> len 0 (unused)
                                 // Canonical 3-bit lit codes: A=000, B=001, C=010, D=011, EOB=100
        bw.write_huff(0b000, 3);
        bw.write_huff(0b001, 3);
        bw.write_huff(0b010, 3);
        bw.write_huff(0b011, 3);
        bw.write_huff(0b100, 3);
        assert_eq!(inflate_raw(&bw.finish(), 4).unwrap(), b"ABCD");
    }
}
