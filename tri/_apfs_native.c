/*
 * Bounded APFS filesystem operations. The Python caller retains snapshot
 * validation, cache publication, and ordinary filesystem fallbacks.
 */
#include <Python.h>

#include <CommonCrypto/CommonDigest.h>
#include <fcntl.h>
#include <stdint.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/xattr.h>
#include <unistd.h>

struct source_entry {
    const char *name;
    uint64_t size;
    uint32_t mode;
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];
};

static int matches_xattrs(int file, const unsigned char *expected, size_t size) {
    static const char provenance[] = "com.apple.provenance";
    char names[sizeof(provenance)];
    ssize_t names_size = flistxattr(file, names, sizeof(names), 0);
    if (names_size == 0)
        return size == 0;
    if (names_size != (ssize_t)sizeof(provenance) || size < 1 || expected[0] != 1 || memcmp(names, provenance, sizeof(provenance)))
        return 0;
    unsigned char value[64];
    ssize_t value_size = fgetxattr(file, provenance, value, sizeof(value), 0, 0);
    return value_size >= 0 && (size_t)value_size == size - 1 && !memcmp(value, expected + 1, value_size);
}

int tri_verify_source_leaf(int parent, const struct source_entry *files, size_t count,
                           const unsigned char *xattrs, size_t xattr_size, int64_t mtime) {
    struct timespec time[2] = {{mtime, 0}, {mtime, 0}};
    unsigned char contents[65537];
    for (size_t i = 0; i < count; i++) {
        const struct source_entry *entry = &files[i];
        if (entry->size > sizeof(contents) - 1 || strchr(entry->name, '/'))
            return 0;
        int file = openat(parent, entry->name, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);
        if (file < 0)
            return 0;
        struct stat info;
        unsigned char digest[CC_SHA256_DIGEST_LENGTH];
        int accepted = !fstat(file, &info) && S_ISREG(info.st_mode) && info.st_nlink == 1 && !info.st_flags &&
                       (uint64_t)info.st_size == entry->size && matches_xattrs(file, xattrs, xattr_size) &&
                       pread(file, contents, entry->size + 1, 0) == (ssize_t)entry->size &&
                       CC_SHA256(contents, (CC_LONG)entry->size, digest) && !memcmp(digest, entry->digest, sizeof(digest)) &&
                       ((info.st_mode & 07777) == entry->mode || !fchmod(file, entry->mode)) && !futimens(file, time);
        close(file);
        if (!accepted)
            return 0;
    }
    return 1;
}

int tri_observe_source_leaf(int parent, struct source_entry *files, size_t count,
                            const unsigned char *xattrs, size_t xattr_size, int64_t mtime) {
    struct timespec time[2] = {{mtime, 0}, {mtime, 0}};
    unsigned char contents[65537];
    for (size_t i = 0; i < count; i++) {
        struct source_entry *entry = &files[i];
        if (!entry->name[0] || strchr(entry->name, '/') || !strcmp(entry->name, ".") || !strcmp(entry->name, ".."))
            return 0;
        int file = openat(parent, entry->name, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);
        if (file < 0)
            return 0;
        struct stat info;
        int accepted = !fstat(file, &info) && S_ISREG(info.st_mode) && info.st_nlink == 1 && !info.st_flags &&
                       info.st_size >= 0 && (uint64_t)info.st_size < sizeof(contents) &&
                       matches_xattrs(file, xattrs, xattr_size) &&
                       pread(file, contents, (size_t)info.st_size + 1, 0) == info.st_size &&
                       CC_SHA256(contents, (CC_LONG)info.st_size, entry->digest) &&
                       ((info.st_mode & 07777) == entry->mode || !fchmod(file, entry->mode)) && !futimens(file, time);
        if (accepted)
            entry->size = (uint64_t)info.st_size;
        close(file);
        if (!accepted)
            return 0;
    }
    return 1;
}

#include <stddef.h>
#include <sys/attr.h>
#include <sys/vnode.h>

struct bulk_file_record {
    uint32_t length;
    attribute_set_t available;
    attrreference_t name;
    fsobj_type_t type;
    uint32_t mode;
};

#include <limits.h>

struct regular_leaf_file {
    char name[NAME_MAX + 1];
    uint32_t mode;
};

int tri_update_regular_leaf(const char *directory, uint32_t set_bits, uint32_t keep_bits,
                            int64_t *total, size_t *file_count) {
    const int parent = open(directory, O_RDONLY | O_DIRECTORY | O_NOFOLLOW_ANY | O_CLOEXEC);
    if (parent < 0)
        return 0;
    const attrgroup_t common = ATTR_CMN_RETURNED_ATTRS | ATTR_CMN_NAME | ATTR_CMN_OBJTYPE | ATTR_CMN_ACCESSMASK;
    struct attrlist query = {.bitmapcount = ATTR_BIT_MAP_COUNT, .commonattr = common,
                             .fileattr = ATTR_FILE_DATALENGTH};
    struct regular_leaf_file files[128];
    unsigned char buffer[32768];
    size_t count = 0;
    int64_t bytes = 0;
    int success = 0;

    while (1) {
        const int rows = getattrlistbulk(parent, &query, buffer, sizeof(buffer), FSOPT_PACK_INVAL_ATTRS);
        if (rows < 0 || (size_t)rows > 128 - count)
            goto done;
        if (rows == 0)
            break;

        size_t offset = 0;
        for (int i = 0; i < rows; i++) {
            struct bulk_file_record row;
            if (offset > sizeof(buffer) - sizeof(row))
                goto done;
            memcpy(&row, buffer + offset, sizeof(row));
            if (row.length < sizeof(row) || row.length > sizeof(buffer) - offset ||
                (row.available.commonattr & common) != common || row.type != VREG ||
                !(row.available.fileattr & ATTR_FILE_DATALENGTH) || row.name.attr_dataoffset <= 0)
                goto done;

            int64_t size;
            const size_t name_pos = offsetof(struct bulk_file_record, name) + (size_t)row.name.attr_dataoffset;
            const size_t name_length = row.name.attr_length;
            if (name_pos < sizeof(row) + sizeof(size) || name_pos >= row.length || name_length < 2 ||
                name_length > sizeof(files[count].name) || name_length > row.length - name_pos)
                goto done;
            const char *name = (const char *)buffer + offset + name_pos;
            if (name[name_length - 1] != '\0' || memchr(name, '\0', name_length - 1) ||
                strchr(name, '/') || !strcmp(name, ".") || !strcmp(name, ".."))
                goto done;
            memcpy(&size, buffer + offset + sizeof(row), sizeof(size));
            if (size < 0 || bytes > INT64_MAX - size)
                goto done;

            memcpy(files[count].name, name, name_length);
            files[count].mode = row.mode & 07777;
            bytes += size;
            count++;
            offset += row.length;
        }
    }

    if (count < 16)
        goto done;
    for (size_t i = 0; i < count; i++) {
        const uint32_t desired = (files[i].mode | set_bits) & keep_bits;
        if (files[i].mode != desired && fchmodat(parent, files[i].name, desired, AT_SYMLINK_NOFOLLOW))
            goto done;
    }
    *total = bytes;
    *file_count = count;
    success = 1;

done:
    close(parent);
    return success;
}

#include <sys/acl.h>
#include <sys/attr.h>
#include <sys/stat.h>
#include <sys/xattr.h>

#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include <zlib.h>

struct compression_header {
    uint32_t magic;
    uint32_t method;
    uint64_t size;
};

struct output_attributes {
    struct timespec created;
    struct timespec modified;
    struct timespec accessed;
    uint32_t mode;
    uint32_t flags;
};

static int ordinary_attrs(int fd, unsigned char *value) {
    const char provenance[] = "com.apple.provenance";
    char names[sizeof(provenance)];
    ssize_t count = flistxattr(fd, names, sizeof(names), 0);
    if (count != 0 && (count != sizeof(names) || memcmp(names, provenance, sizeof(names))))
        return -1;

    acl_t extended = acl_get_fd_np(fd, ACL_TYPE_EXTENDED);
    if (extended != NULL) {
        acl_free(extended);
        return -1;
    }
    if (errno != ENOENT)
        return -1;
    if (count == 0)
        return 0;
    ssize_t size = fgetxattr(fd, provenance, value + 1, 64, 0, 0);
    if (size < 0)
        return -1;
    value[0] = 1;
    return (int)size + 1;
}

static int time_matches(struct timespec a, struct timespec b) {
    return a.tv_sec == b.tv_sec && a.tv_nsec == b.tv_nsec;
}

static int compact_one(int parent, const char *name, int scratch, const char *tmp, z_stream *encoder) {
    int source = openat(parent, name, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);
    if (source < 0)
        return 0;
    struct stat info;
    unsigned char source_attrs[65];
    unsigned char data[65537];
    unsigned char encoded[3802];
    int result = 0;
    int input_attrs = -1;
    if (fstat(source, &info) || !S_ISREG(info.st_mode) || info.st_nlink != 1 ||
        info.st_flags || (info.st_mode & 07000) || !info.st_blocks || info.st_size < 2048 || info.st_size > 65536)
        goto source_done;
    input_attrs = ordinary_attrs(source, source_attrs);
    if (input_attrs < 0 || pread(source, data, (size_t)info.st_size + 1, 0) != info.st_size)
        goto source_done;
    struct compression_header header = {0x636d7066, 3, (uint64_t)info.st_size};
    memcpy(encoded, &header, sizeof(header));
    uLongf compressed = sizeof(encoded) - sizeof(header);
    if (encoder != NULL && deflateReset(encoder) == Z_OK) {
        encoder->next_in = data;
        encoder->avail_in = (uInt)info.st_size;
        encoder->next_out = encoded + sizeof(header);
        encoder->avail_out = (uInt)compressed;
        if (deflate(encoder, Z_FINISH) != Z_STREAM_END)
            goto source_done;
        compressed = encoder->total_out;
    } else if (compress2(encoded + sizeof(header), &compressed, data, (size_t)info.st_size, 6) != Z_OK) {
        goto source_done;
    }
    compressed += sizeof(header);
    if (compressed > (uLongf)info.st_size / 4)
        goto source_done;

    int target = openat(scratch, tmp, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (target < 0)
        goto source_done;
    unsigned char target_attrs[65];
    unsigned char verified[65537];
    struct stat after, current;
    struct attrlist request = {
        .bitmapcount = ATTR_BIT_MAP_COUNT,
        .commonattr = ATTR_CMN_CRTIME | ATTR_CMN_MODTIME | ATTR_CMN_ACCTIME | ATTR_CMN_ACCESSMASK | ATTR_CMN_FLAGS,
    };
    struct output_attributes values = {
        info.st_birthtimespec, info.st_mtimespec, info.st_atimespec, info.st_mode & 07777, UF_COMPRESSED,
    };
    if (ordinary_attrs(target, target_attrs) != input_attrs || memcmp(source_attrs, target_attrs, (size_t)input_attrs) ||
        fsetxattr(target, "com.apple.decmpfs", encoded, compressed, 0, 0) ||
        fsetattrlist(target, &request, &values, sizeof(values), 0) ||
        pread(target, verified, (size_t)info.st_size + 1, 0) != info.st_size || memcmp(verified, data, (size_t)info.st_size) ||
        fstat(target, &after) || after.st_mode != info.st_mode || after.st_gid != info.st_gid || after.st_uid != info.st_uid ||
        !time_matches(after.st_birthtimespec, info.st_birthtimespec) ||
        !time_matches(after.st_mtimespec, info.st_mtimespec) ||
        fstatat(parent, name, &current, AT_SYMLINK_NOFOLLOW) || current.st_ino != info.st_ino ||
        !time_matches(current.st_ctimespec, info.st_ctimespec))
        goto target_done;
    result = renameat(scratch, tmp, parent, name) == 0;
target_done:
    close(target);
    if (!result)
        unlinkat(scratch, tmp, 0);
source_done:
    close(source);
    return result;
}

size_t tri_direct_compact(int parent, int scratch, const char *const *files, size_t start, size_t count, uint8_t *created) {
    z_stream stream = {0};
    z_stream *encoder = deflateInit(&stream, 6) == Z_OK ? &stream : NULL;
    size_t compacted = 0;
    for (size_t i = 0; i < count; i++) {
        char name[32];
        snprintf(name, sizeof(name), "%zu", start + i);
        created[i] = compact_one(parent, files[i], scratch, name, encoder);
        compacted += created[i];
    }
    if (encoder != NULL)
        deflateEnd(encoder);
    return compacted;
}


static struct PyModuleDef module = {
    PyModuleDef_HEAD_INIT,
    .m_name = "_apfs_native",
    .m_size = 0,
};

PyMODINIT_FUNC PyInit__apfs_native(void) {
    return PyModule_Create(&module);
}

#include <fcntl.h>
#include <stdint.h>
#include <string.h>
#include <sys/attr.h>
#include <sys/stat.h>
#include <sys/xattr.h>
#include <unistd.h>

struct source_file {
    const char *name;
    const unsigned char *plain;
    const unsigned char *zlib_data;
    size_t size;
    size_t packed_size;
    uint32_t mode;
};

struct metadata {
    struct timespec modified;
    struct timespec accessed;
    uint32_t mode;
    uint32_t flags;
};

static int write_verified(int directory, const struct source_file *file, int64_t timestamp) {
    unsigned char encoded[3802];
    struct {
        uint32_t magic;
        uint32_t method;
        uint64_t size;
    } header = {0x636d7066, 3, file->size};
    _Static_assert(sizeof(header) == 16, "unexpected APFS compression header size");
    if (file->size < 2048 || file->size > 65536 || !file->packed_size || strchr(file->name, '/') ||
        file->packed_size + sizeof(header) > sizeof(encoded) || file->packed_size + sizeof(header) > file->size / 4)
        return 0;
    memcpy(encoded, &header, sizeof(header));
    memcpy(encoded + sizeof(header), file->zlib_data, file->packed_size);
    int fd = openat(directory, file->name, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0)
        return 0;
    struct attrlist request = {
        .bitmapcount = ATTR_BIT_MAP_COUNT,
        .commonattr = ATTR_CMN_MODTIME | ATTR_CMN_ACCTIME | ATTR_CMN_ACCESSMASK | ATTR_CMN_FLAGS,
    };
    struct metadata attrs = {{timestamp, 0}, {timestamp, 0}, file->mode, UF_COMPRESSED};
    unsigned char plain[65537];
    int accepted = !fsetxattr(fd, "com.apple.decmpfs", encoded, file->packed_size + sizeof(header), 0, 0) &&
                   !fsetattrlist(fd, &request, &attrs, sizeof(attrs), 0) &&
                   pread(fd, plain, file->size + 1, 0) == (ssize_t)file->size && !memcmp(plain, file->plain, file->size);
    close(fd);
    if (!accepted)
        unlinkat(directory, file->name, 0);
    return accepted;
}

size_t tri_write_packed_source(int directory, const struct source_file *files, size_t count, int64_t timestamp, uint8_t *written) {
    size_t accepted = 0;
    for (size_t i = 0; i < count; i++) {
        written[i] = write_verified(directory, &files[i], timestamp);
        accepted += written[i];
    }
    return accepted;
}
