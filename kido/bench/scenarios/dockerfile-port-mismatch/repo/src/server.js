const express = require("express");

const app = express();
const port = process.env.PORT || 8080;
app.get("/health", (req, res) => res.send("ok"));
app.listen(port, () => console.log(`payments listening on port ${port}`));
