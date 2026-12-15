import io
import logging
import re
from datetime import datetime

import numpy as np
import pandas as pd
import requests

import ops_qc

gear_class_dict = {
    "Bottom trawl": "mobile",
    "Potting": "stationary",
    "Long lining": "mobile",
    "Trawling": "mobile",
    "Midwater trawl": "mobile",
    "Purse seine netting": "mobile",
    "Bottom trawling": "mobile",
    "Research": "mobile",
    "Education": "mobile",
    "Bottom long line": "mobile",
    "Waka": "mobile",
}


class MangopareStandardReader:
    """
    Read Mangopare temperature and pressure data for applying quality control.
    Right now this is all done using pandas dataframes for consistency with
    the Berring Data Collective.
    Inputs:
        filetype: 'sensor' or 'fisherdata'

        Load Mangopare csv data into a pandas dataframe, then convert to xarray.
        Converts column names to be consistent with BDC QC.
        Inputs:
            filename: mangopare csv file to be read
            self.startstring: name of first column in order to skip header,
                example: startstring = 'DateTime (UTC)'
            self.dateformat: date format to convert to pd.datetime object
                example: dateformat = '%Y%m%dT%H%M%S'
        Output:
            self.ds = xarray dataset including data attributes

        To do: UPDATE GLOBAL ATTRIBUTES I.E. LIKE CORA.  Maybe global ATTRIBUTES
        variable (dictionary) is needed
    """

    def __init__(
        self,
        filename,
        filetype="sensor",
        dateformat="%Y%m%dT%H%M%S",
        startstring="DateTime (UTC)",
        skip_rows=11,
        default_reset_value=44.444,
        logger=logging,
    ):
        self.filename = filename
        self.filetype = filetype
        self.dateformat = dateformat
        self.startstring = startstring
        self.skip_rows = skip_rows
        self.default_reset_value = default_reset_value
        self.logger = logger

        self.global_attrs = {
            "date_quality_controlled": datetime.now()
            .astimezone()
            .strftime("%Y-%m-%dT%H:%M:%S %z"),
            "quality_control_repository": "https://github.com/metocean/moana-qc",
            #'QC git revision': str(subprocess.check_output(['git', 'log', '-n', '1', '--pretty=tformat:%h-%ad', '--date=short']).strip()),
            "qc_package_version": ops_qc.__version__,
            "raw_data_filename": self.filename,
        }

    def _read_mangopare_csv(self):
        """
        Opens a mangopare csv file in pandas, formats the data, converts to xarray
        """
        try:
            self.start_line = self._calc_header_rows(default_skiprows=self.skip_rows)
            self.df = pd.read_csv(
                self.filename,
                skiprows=self.start_line,
                on_bad_lines="error",
                float_precision="round_trip",
            )
        except Exception:
            self.logger.exception(f"Could not read csv file {self.filename} due")
            raise

    def _format_df_data(self):
        """
        Miscellaneous Mangopare data formatting
        If there is more than one observation at the same time,
        only keeps first one.
        """
        try:
            DEPTH_COLUMNS = ["Depth", "Pressure"]
            depth_col = [col for col in self.df.columns if col in DEPTH_COLUMNS]
            if len(depth_col) == 1:
                self.df.rename(
                    columns={
                        str(depth_col[0]): "PRESSURE",
                        "DateTime (UTC)": "DATETIME",
                        "Lat": "LATITUDE",
                        "Lon": "LONGITUDE",
                        "Temperature C": "TEMPERATURE",
                    },
                    inplace=True,
                )
            else:
                self.logger.error(f"Column name not recognized in {self.filename}")
            self.df["DATETIME"] = pd.to_datetime(
                self.df["DATETIME"], format=self.dateformat, errors="coerce"
            )
            # if duplicate datetimes, only keep first
            self.df = self.df.drop_duplicates(subset=["DATETIME"], keep="first")
            self.df["TEMPERATURE"] = pd.to_numeric(
                self.df["TEMPERATURE"], errors="coerce"
            )
            # Convert 0 lat/lon to nan, since 0 is bad value, but don't drop
            self.df["LONGITUDE"] = self.df["LONGITUDE"].replace(0, np.nan)
            self.df["LATITUDE"] = self.df["LATITUDE"].replace(0, np.nan)

        except Exception:
            self.logger.exception(f"Formatting of data failed for {self.filename}")
            raise

    def _convert_df_to_ds(self):
        """
        Sets dims and coords, converts to xaxrray dataset.
        """
        # Drop rows with bad temp or depth data (not sure why I did this, commented out
        # and replaced with dropped if any variable is nan)
        # self.df = self.df.dropna(how='any', subset=['DATETIME', 'TEMPERATURE', 'PRESSURE'])
        # Drop rows with any nan
        self.df = self.df.dropna(axis=0, how="any")
        try:
            self.df = self.df.set_index(["DATETIME"])
            self.ds = self.df.to_xarray().set_coords(["LATITUDE", "LONGITUDE"])
        except Exception:
            self.logger.exception(f"Could not convert df to ds for {self.filename}")
            raise

    def _identify_sensor_resets(self):
        """
        Creates a list of the reset codes, if any, that correspond to any rows with
        the default reset value (temp = 44.444).  This is later added as a global
        attribute to the xarray dataset.  This is kind of a mess now.
        """
        try:
            self.global_attrs["reset_codes_data"] = "None"
            self.global_attrs["reset_codes_timestamps"] = "None"
            self.global_attrs["reset_codes_index"] = "None"
            resetmask = np.isclose(
                self.df["TEMPERATURE"].to_numpy(), self.default_reset_value, 0.001
            )
            if resetmask.any():
                found_reset_codes = self.df.loc[resetmask, "PRESSURE"].to_numpy(
                    dtype="int"
                )
                found_reset_codes_timestamps = self.df.loc[resetmask].index.to_numpy(
                    dtype="datetime64[ns]"
                )
                found_reset_codes_index = np.where(resetmask)[0]
                self.global_attrs["reset_codes_data"] = ", ".join(
                    str(x) for x in found_reset_codes
                )
                self.global_attrs["reset_codes_timestamps"] = ", ".join(
                    str(x) for x in found_reset_codes_timestamps
                )
                self.global_attrs["reset_codes_index"] = ", ".join(
                    str(x) for x in found_reset_codes_index
                )
        except Exception:
            self.logger.exception(
                f"Unable to calculate sensor resets for {self.filename}"
            )
            raise

    def _calc_header_rows(self, default_skiprows=13):
        """
        The datafile header size changes with different Mangopare firmware.
        Looks for startstring to indicate end of header.
        """
        start_line = False
        try:
            with open(self.filename) as f:
                for line_num, row_data in enumerate(f):
                    data = row_data.split(",")
                    if data[0] == self.startstring:
                        start_line = line_num
        except Exception:
            # if it can't calculate the line to start at, use the default
            # will probably fail though
            if not start_line:
                start_line = default_skiprows
            self.logger.exception(
                f"Could not calculate number of header rows, attempting to use default of {start_line}"
            )
            raise

        return start_line

    def _load_global_attributes(self):
        # Add attributes from csv file header
        try:
            with open(self.filename) as f:
                for _ in range(self.start_line):
                    row = f.readline().split(",")
                    attr_name = row[0]
                    # extract units from attr_name and
                    # append to attr_val
                    res = re.findall(r"\(.*?\)", attr_name)
                    if not res:
                        res = ""
                    else:
                        res = " " + res[0]
                    if attr_name == "Cellular upload position":
                        attr_val = str(row[1].strip()) + ", " + str(row[2].strip())
                    else:
                        attr_val = str(row[1].strip()) + res
                    # remove 'illegal' characters
                    attr_name = re.sub(r"[\(\[].*?[\)\]]", "", attr_name).strip()
                    attr_name = re.sub(" ", "_", attr_name).lower()
                    self.ds.attrs[attr_name] = attr_val
                for name, value in self.global_attrs.items():
                    self.ds.attrs[name] = value
        except Exception:
            self.logger.exception(
                f"Could not load global attributes for {self.filename}"
            )
            raise

    def run(self):
        # read file based on self.filetype
        self._read_mangopare_csv()
        self._format_df_data()
        self._identify_sensor_resets()
        self._convert_df_to_ds()
        self._load_global_attributes()
        return self.ds


class MangopareMetadataReader:
    """
    Read Mangopare fisher metadata in order to classify gear and
    to assign email addresses to Mangopare serial number.
    """

    def __init__(
        self,
        metafile="/data/obs/mangopare/incoming/Fisherman_details/Trial_fisherman_database.csv",
        username: str | None = None,
        token: str | None = None,
        dateformat="%Y%m%dT%H%M%S",
        gear_class=gear_class_dict,
        logger: logging.Logger | None = None,
    ):
        self.metafile = metafile
        self.username = username
        self.token = token
        self.dateformat = dateformat
        self.gear_class = gear_class
        self.logger = logger or logging.getLogger(__name__)

    def _load_fisher_metadata(self):
        """
        Read fisher metadata csv file provided by Zebra-Tech either from
        github or csv file path
        """
        date_cols = ["Date supplied", "Date returned"]

        try:
            source: str | io.StringIO
            read_kwargs: dict = {"on_bad_lines": "skip"}

            if "raw.githubusercontent.com" in self.metafile:
                with requests.Session() as github_session:
                    if self.username and self.token:
                        github_session.auth = (self.username, self.token)
                    response = github_session.get(self.metafile, timeout=30)
                    response.raise_for_status()
                source = io.StringIO(response.text)
            else:
                source = self.metafile
                read_kwargs["encoding_errors"] = "replace"

            df = pd.read_csv(source, **read_kwargs)

            for col in date_cols:
                df[col] = pd.to_datetime(df[col], dayfirst=True)

            self.fisher_metadata = df

        except Exception:
            self.logger.exception(
                f"Could not load fisher metadata from {self.metafile}"
            )
            raise

    def _format_fisher_metadata(self):
        """
        Classifies gear to stationary or mobile based on gear type
        If no end date is specified, replace with today's date.
        """
        try:
            self.fisher_metadata["Gear Class"] = "unknown"
            self.fisher_metadata["Fishing method"] = self.fisher_metadata[
                "Fishing method"
            ].str.strip()
            for gvessel, gclass in self.gear_class.items():
                self.fisher_metadata.loc[
                    self.fisher_metadata["Fishing method"] == gvessel, "Gear Class"
                ] = gclass
            self.fisher_metadata["Date returned"] = self.fisher_metadata[
                "Date returned"
            ].fillna(pd.Timestamp.now())
        except Exception:
            self.logger.exception(
                f"Could not load fisher metadata from {self.metafile}"
            )
            raise

    def run(self):
        # read file based on self.filetype
        try:
            self._load_fisher_metadata()
            self._format_fisher_metadata()
            return self.fisher_metadata
        except Exception:
            self.logger.exception(f"Could not load data from {self.metafile}")
            raise
