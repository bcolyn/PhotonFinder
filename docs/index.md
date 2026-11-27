# PhotonFinder Documentation

Welcome to the PhotonFinder documentation. PhotonFinder is a desktop application for managing astronomical files, allowing users to define library roots (directories) and search through files within these libraries.

## Overview

PhotonFinder (also known as AstroFileManager) is designed to help astronomers and astrophotographers organize, search, and manage their astronomical image files. The application provides powerful filtering and search capabilities to quickly locate specific files based on various metadata criteria.

## Key Features

### Core Functionality
- **Tabbed Interface** - Multitasking support with multiple search tabs for efficient workflow
- **Thumbnail View** - Browse search results as thumbnail tiles instead of a table; thumbnails are made in the background as you scroll
- **Offline Operations** - Most functions work offline; searches can be performed without original files available (perfect for external media)
- **Advanced Search & Filtering** - Narrow down searches using multiple criteria including:
  - Cone search around given coordinates
  - Exposure time, date ranges (local time or UTC), observing night, telescope, binning, gain, temperature
  - FITS header text search
  - Custom metadata filters

### File Format Support
- **Compressed FITS Files** - Full support for gzip, bzip2, and xz compressed FITS files for space saving
- **XISF Files** - Supports XISF files with FITS keywords (as produced by PixInsight, N.I.N.A.)
- **JPEG and PNG Pictures** - Optionally lists the processed results and reference shots kept next to your data, per library root; they can be viewed, plate-solved and added to projects ([details](pictures.md))
- **Multiple Formats** - Handles various astronomical files produced by SGP, N.I.N.A., APT (AstroPhotography Tool) and more.

### Advanced Tools
- **Batch Plate Solving** - Automated plate solving using ASTAP, Astrometry.net, solve-field installed under WSL ([setup guide](solve-field-wsl.md)), or Seti Astro Suite Pro's Gaia solver ([setup guide](saspro-solver.md))
- **Aberration Inspector** - The image viewer can show an image's corners, edge midpoints and centre side by side, to check star shapes for tilt, coma or field curvature ([details](menu-items.md#aberration-inspector))
- **Calibration Frame Matching** - Find matching calibration files (darks, flats) for your light frames
- **Data Export** - Export LIGHT files with calibration data for easy import into stacking programs
- **File Management** - Find files used in processing and identify unprocessed data
- **Telescopius Integration** - Check your Telescopius observing lists for objects that have already been imaged (requires a Telescopius API key, set under Settings)
- **AI Agent Access (MCP)** - Let Claude and other MCP clients search your library and read file metadata

### Database & Library Management
- **SQLite Database** - Efficient metadata storage and retrieval
- **Library Roots** - Define and manage multiple library directories
- **Automated Scanning** - Keep your database updated with file changes
- **Backup & Restore** - Database backup and restoration capabilities

### Reporting & Analysis
- **Reports** - Export file lists and metadata, summarize integration time per target, and compare your images with a catalog or a Telescopius list
- **Target Lists** - Create Telescopius-compatible target lists
- **Usage Analytics** - Track your imaging data and storage usage

## Technology Stack

- **UI Framework**: PySide6 (Qt for Python)
- **Database**: SQLite with Peewee ORM
- **Packaging**: PyInstaller for creating standalone executables

## Getting Started

1. Install PhotonFinder following the [installation guide](installation.md)
2. Create or open a database to store your file metadata
3. Add library roots pointing to your astronomical file directories
4. Scan your libraries to populate the database
5. Use the search and filter features to find specific files
6. Explore the various menu options described in the [menu items guide](menu-items.md)

## Documentation Contents

- [Installation Guide](installation.md) - How to install and set up PhotonFinder
- [Menu Items Reference](menu-items.md) - Complete guide to all menu options and features
- [JPEG and PNG Pictures](pictures.md) - Including pictures in a library, and what PhotonFinder does with them
- [Plate Solving with solve-field on WSL](solve-field-wsl.md) - Install an offline plate solver in Ubuntu on WSL and use it from PhotonFinder
- [Plate Solving with Seti Astro Suite Pro](saspro-solver.md) - Use SASpro's offline Gaia solver from PhotonFinder
- [AI Agent Access (MCP)](mcp.md) - Connect Claude Code or another MCP client to your library

## Support

For issues, questions, or contributions, please refer to the project repository.
