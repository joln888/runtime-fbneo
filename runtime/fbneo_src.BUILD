# BUILD file injected into @fbneo_src (libretro/FBNeo pinned commit) so the
# checkout can be repacked into the tarball shape build_fbneo.sh expects.
package(default_visibility = ["//visibility:public"])

filegroup(
    name = "all_src",
    srcs = glob(
        ["**"],
        exclude = [
            "**/.git/**",
            "**/.github/**",
            "**/.gitignore",
            "**/.gitattributes",
        ],
    ),
)
